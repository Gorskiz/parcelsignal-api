"""Comparable search and report-generation helpers."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import tempfile
import time
import zipfile
from html import escape as html_escape
from datetime import UTC, date, datetime, timedelta
from math import asin, cos, radians, sin, sqrt
from pathlib import Path
from typing import Any
from urllib.parse import quote
from xml.sax.saxutils import escape as xml_escape

from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Image as RLImage, KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from . import db
from .provenance import coverage_for
from .sources import DISCLAIMER_TEXT


SAMPLE_EVALUATION_RECORDS: tuple[dict[str, Any], ...] = ()

def _sample_records() -> list[dict[str, Any]]:
    return [{**row, "sample": True} for row in SAMPLE_EVALUATION_RECORDS]


_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "id": ("record_key", "aan", "id", "parcel_id", "pid"),
    "address": ("civic_address", "address", "Civic_Address", "Address"),
    "pid": ("pid", "PID", "parcel_id"),
    "municipality": ("municipal_unit", "municipality", "Municipality", "county"),
    "community": ("community", "Community", "county"),
    "property_type": ("inferred_property_class", "property_type", "Property_Type", "type", "class"),
    "acres": ("land_acres", "acres", "lot_acres", "lot", "land_area_acres"),
    "space_sqft": ("residential_sqft", "commercial_total_sqft", "space_sqft", "bld_area", "building_area_sqft", "floor_area_sqft"),
    "units": ("residential_living_units", "commercial_living_units", "units", "proposed_units", "total_end_units"),
    "assessed_value": ("assessed_value", "taxable_assessed_value", "assessment_value", "assessed"),
    "permit_count": ("permit_count", "hrm_permit_count", "cbrm_permit_count"),
    "permit_value_sum": ("permit_value_sum", "permit_value", "construction_value"),
    "latest_permit_date": ("latest_permit_date", "permit_date", "issued_date"),
    "latest_sale_date": ("latest_sale_date", "sale_date", "Sale Date", "SALE_DATE"),
    "latest_sale_price": ("latest_sale_price", "sale_price", "Sale Price", "SALE_PRICE"),
    "latest_sale_validity": ("latest_sale_validity",),
    "sales_count": ("sales_count",),
    "max_sale_price": ("max_sale_price",),
    "year_built": ("residential_year_built", "commercial_year_built", "year_built"),
    "dwelling_count": ("dwelling_count",),
    "bedrooms": ("bedrooms",),
    "bathrooms": ("bathrooms",),
    "construction_grade": ("construction_grade", "grade"),
    "style": ("residential_style", "style"),
    "garage": ("garage",),
    # property_intelligence stores zoning_code/zoning_name; the bare aliases
    # only exist on legacy sample rows.
    "zoning": ("zoning_code", "zoning", "Zoning", "ZONE"),
    "zoning_name": ("zoning_name",),
    "lat": ("lat", "latitude"),
    "lon": ("lon", "lng", "longitude"),
    "source": ("enrichment_sources", "source", "source_id"),
    "permit_description": ("permit_signal", "description", "Work_Description"),
}


def search_comparables(
    *,
    location: str,
    property_type: str,
    acres: float | None,
    space_sqft: float | None,
    proposed_units: int | None,
    municipality: str,
    subject_mode: str | None = None,
    radius_km: float | None = None,
    suburban_exclude_communities: list[str] | None = None,
    limit: int = 10,
    engine_mode: str | None = None,
    sale_window_months: int | None = None,
    account_email: str | None = None,
    effective_date: date | None = None,
) -> dict[str, Any]:
    capped_limit = max(1, min(int(limit or 10), 50))
    bounded_radius = _float_or_none(radius_km)
    if bounded_radius is not None:
        bounded_radius = max(0.5, min(bounded_radius, 100.0))
    # 'resale' is the default: screened market resales inside a sale window,
    # ranked by recency/attribute similarity with a time-adjustment index.
    # 'development' keeps the buyer-behaviour development screen for
    # development-site searches.
    normalized_mode = "development" if _clean_text(engine_mode).lower().startswith("dev") else "resale"
    window_months = max(6, min(int(sale_window_months or 36), 120))
    subject = {
        "effective_date": (effective_date or date.today()).isoformat(),
        "location": _clean_text(location),
        "property_type": _clean_text(property_type),
        "acres": acres,
        "space_sqft": space_sqft,
        "proposed_units": proposed_units,
        "municipality": _clean_text(municipality),
        "subject_mode": _clean_text(subject_mode),
    }
    filters = {
        "radius_km": bounded_radius,
        "search_basis": "radius" if bounded_radius is not None else "same-submarket/municipality",
        "limit": capped_limit,
        "engine_mode": normalized_mode,
        "sale_window_months": window_months if normalized_mode == "resale" else None,
    }

    rows, mode, resolved_subject = _load_property_records(
        subject=subject,
        radius_km=bounded_radius,
        limit=capped_limit,
        engine_mode=normalized_mode,
        sale_window_months=window_months,
    )
    subject.update({key: value for key, value in resolved_subject.items() if value not in (None, "")})
    scored = [_score_record(row, subject, engine_mode=normalized_mode) for row in rows if _credible_comparable_class(row, subject)]
    class_gated = len(rows) - len(scored)
    radius_gated = 0
    if bounded_radius is not None and subject.get("lat") is not None and subject.get("lon") is not None:
        in_radius = [row for row in scored if row.get("distance_km") is None or row["distance_km"] <= bounded_radius]
        radius_gated = len(scored) - len(in_radius)
        scored = in_radius

    if normalized_mode == "development":
        evidence_screen = _apply_hrm_evidence_screen(
            subject=subject,
            candidates=scored,
            property_type=property_type,
            radius_km=bounded_radius,
            suburban_exclude_communities=suburban_exclude_communities,
        )
        if evidence_screen.get("applied"):
            scored = list(evidence_screen.get("survivors", []))
    else:
        evidence_screen = {"applied": False, "reason": "resale mode does not apply the development evidence screen"}

    time_index = _load_time_index(effective_date=effective_date) if mode == "postgres" else {}
    _annotate_time_adjustment(scored, time_index, effective_date=effective_date)

    if normalized_mode == "resale":
        scored.sort(
            key=lambda item: (
                item["score"],
                -(item["sale_recency_months"] if item.get("sale_recency_months") is not None else 9999),
                item.get("assessed_value") or 0,
            ),
            reverse=True,
        )
    else:
        scored.sort(key=lambda item: (item["score"], item.get("confidence_rank", 0), item.get("assessed_value") or 0), reverse=True)
    results = scored[:capped_limit]

    # User-supplied MLS comps merge in after the class/radius gates, the
    # development evidence screen, and the limit slice: the user chose these
    # comps, so they are never silently dropped, never compete with public
    # records for the result cap, and never enter the evidence work-file
    # exports served by the unauthenticated evidence download endpoint.
    mls_results: list[dict[str, Any]] = []
    if account_email and mode == "postgres":
        from .mls_import import load_user_mls_comps

        mls_records = load_user_mls_comps(account_email)
        mls_results = [_score_record(record, subject, engine_mode=normalized_mode) for record in mls_records]
        for item in mls_results:
            item["match_quality"] = "user-supplied MLS comparable"
            # Unmatched imports carry almost no scoreable attributes; keep a
            # visible floor so they rank as usable-with-verification evidence.
            item["score"] = max(int(item.get("score") or 0), 20)
        mls_results = [r for r in mls_results if not _parse_date(r.get("latest_sale_date")) or _parse_date(r["latest_sale_date"]) <= (effective_date or date.today())]
        _annotate_time_adjustment(mls_results, time_index, effective_date=effective_date)
        mls_results.sort(key=lambda item: item["score"], reverse=True)

    suggestions: list[dict[str, Any]] = []
    if mode == "postgres" and not results:
        suggestions = _empty_result_suggestions(
            subject,
            filters,
            live_row_count=len(rows),
            class_gated=class_gated,
            radius_gated=radius_gated,
            evidence_screen=evidence_screen,
            engine_mode=normalized_mode,
            sale_window_months=window_months,
        )
    source_note = (
        (
            "Screened market resales: validity-flagged transfers excluded, sales limited to the "
            f"{window_months}-month effective-date window, ranked by physical attributes, location and recency. "
            "The province-wide time index is coarse context and requires appraiser acceptance. Verify comparable evidence against the official source of record."
            if normalized_mode == "resale"
            else "Development-site screen: PVSC sales qualified by post-sale HRM permit/subdivision evidence. "
            "Verify comparable evidence against the official source of record."
        )
        if mode == "postgres"
        else "Using demonstration records for this preview. "
        "Verify comparable evidence against the official source of record."
    )
    if mls_results:
        results = [*results, *mls_results]
        source_note += (
            f" Includes {len(mls_results)} user-supplied MLS comparable(s) imported under the account holder's "
            "own MLS licence — not from public open-data sources."
        )
    return {
        "subject": subject,
        "filters": filters,
        "count": len(results),
        "results": results,
        "user_mls_count": len(mls_results),
        "suggestions": suggestions,
        "evidence_screen": {key: value for key, value in evidence_screen.items() if key not in {"survivors"}},
        "source": {
            "mode": mode,
            "note": source_note,
            "disclaimer": DISCLAIMER_TEXT,
        },
    }


def _empty_result_suggestions(
    subject: dict[str, Any],
    filters: dict[str, Any],
    *,
    live_row_count: int,
    class_gated: int,
    radius_gated: int,
    evidence_screen: dict[str, Any],
    engine_mode: str = "resale",
    sale_window_months: int = 36,
) -> list[dict[str, Any]]:
    suggestions: list[dict[str, Any]] = []
    if engine_mode == "resale" and sale_window_months < 120:
        widened_window = min(sale_window_months * 2, 120)
        suggestions.append({
            "filter": "sale_window_months",
            "action": "extend_sale_window",
            "suggested_value": widened_window,
            "message": f"Extend the sale window to {widened_window} months",
        })
    if evidence_screen.get("applied") and not evidence_screen.get("survivor_count"):
        suggestions.append({
            "filter": "sale_window",
            "action": "extend_sale_window",
            "message": "Extend the sale window; every sale candidate was rejected by the 36-month post-sale evidence screen",
        })
    radius = _float_or_none(filters.get("radius_km"))
    if radius is not None and radius < 100.0 and (radius_gated or live_row_count == 0):
        widened = round(min(radius * 2, 100.0), 1)
        suggestions.append({
            "filter": "radius_km",
            "action": "widen_radius",
            "suggested_value": widened,
            "message": f"Widen radius to {widened:g} km",
        })
    if _class_token(subject.get("property_type")) and (class_gated or live_row_count == 0):
        suggestions.append({
            "filter": "property_type",
            "action": "relax_property_use",
            "message": "Relax property use to include related classes",
        })
    municipality = _clean_text(subject.get("municipality"))
    if live_row_count == 0 and municipality:
        suggestions.append({
            "filter": "municipality",
            "action": "broaden_location",
            "message": f"Broaden the search beyond {municipality}",
        })
    if not suggestions:
        suggestions.append({
            "filter": "scale",
            "action": "relax_scale_bands",
            "message": "Relax the acreage, unit, or building-area bands",
        })
    return suggestions


def generate_comparable_set_report(
    *,
    company_name: str,
    prepared_for: str,
    prepared_by: str,
    design_cue: str,
    notes: str | None,
    subject: dict[str, Any],
    comparables: list[dict[str, Any]],
    design_preset: str | None = None,
    custom_design_text: str | None = None,
    selected_sections: list[str] | None = None,
    accent_color: str | None = None,
    logo_data_url: str | None = None,
    report_dir: str | Path | None = None,
) -> dict[str, Any]:
    adapter = DeepSeekComparableReportAdapter()
    if adapter.enabled:
        return adapter.generate(
            company_name=company_name,
            prepared_for=prepared_for,
            prepared_by=prepared_by,
            design_cue=design_cue,
            notes=notes,
            subject=subject,
            design_preset=design_preset,
            custom_design_text=custom_design_text,
            selected_sections=selected_sections,
            accent_color=accent_color,
            logo_data_url=logo_data_url,
            comparables=comparables,
            report_dir=report_dir,
        )
    return LocalComparableReportGenerator().generate(
        company_name=company_name,
        prepared_for=prepared_for,
        prepared_by=prepared_by,
        design_cue=design_cue,
        notes=notes,
        subject=subject,
        design_preset=design_preset,
        custom_design_text=custom_design_text,
        selected_sections=selected_sections,
        accent_color=accent_color,
        logo_data_url=logo_data_url,
        comparables=comparables,
        report_dir=report_dir,
    )


class DeepSeekComparableReportAdapter:
    """Backend-only AI report-brief adapter used as an internal worker seam.

    The browser never receives OpenCode/provider credentials and never asks an AI
    to write binaries. When enabled, OpenCode gets a compact JSON brief (subject,
    aggregate comparable stats, selected style inputs) and may return small JSON
    copy/design hints. The deterministic local generator still creates the DOCX/PDF.
    """

    def __init__(self) -> None:
        self.enabled = os.environ.get("PARCELSIGNAL_USE_OPENCODE_REPORT_WORKER") == "1"
        self.command = os.environ.get("PARCELSIGNAL_OPENCODE_COMMAND", "opencode").strip() or "opencode"
        self.model = os.environ.get("PARCELSIGNAL_OPENCODE_MODEL", "opencode/deepseek-flash-v4").strip()

    def generate(self, **kwargs: Any) -> dict[str, Any]:
        brief = self._run_worker(kwargs)
        return LocalComparableReportGenerator().generate(**kwargs, ai_brief=brief)

    def _run_worker(self, payload: dict[str, Any]) -> dict[str, Any]:
        executable = shutil.which(self.command)
        if not executable:
            return {"status": "unavailable", "note": "OpenCode CLI is not installed in the backend worker runtime."}
        compact = _compact_report_payload(payload)
        prompt = (
            "You are ParcelSignal's internal senior appraisal-report designer and analyst running inside a backend-only worker. "
            "Use ONLY the supplied JSON facts. Think like a professional Nova Scotia developer/appraiser packet designer: "
            "choose a restrained visual theme, expose the strongest facts as dashboard cards, and write crisp analyst callouts that feel bespoke, not templated. "
            "Return ONLY compact JSON with keys: "
            "executive_summary (max 90 words, polished narrative), design_notes (max 40 words), accent_color (hex), "
            "section_titles (object mapping existing section names to polished titles), "
            "layout_theme (max 8 words), metric_cards (array of up to 4 short label/value cards), "
            "and callouts (array of up to 3 concise visual callout strings). "
            "Do not invent facts; if a fact is missing, frame it as verification required. Design for a polished appraisal/developer PDF packet.\n"
            + json.dumps(compact, separators=(",", ":"), default=str)
        )
        if self.model and not self.model.startswith("opencode/"):
            return {
                "status": "unavailable",
                "note": "Refusing non-OpenCode subscription model; set PARCELSIGNAL_OPENCODE_MODEL to an opencode/... GO subscription model.",
            }
        timeout = int(os.environ.get("PARCELSIGNAL_OPENCODE_TIMEOUT_SECONDS", "45") or "45")
        cmd = [executable, "run", prompt]
        if self.model:
            cmd.extend(["--model", self.model])
        with tempfile.TemporaryDirectory(prefix="parcelsignal-report-worker-") as cwd:
            try:
                completed = subprocess.run(
                    cmd,
                    cwd=cwd,
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=max(10, min(timeout, 120)),
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                return {"status": "unavailable", "note": f"OpenCode worker unavailable: {exc.__class__.__name__}"}
        if completed.returncode != 0:
            return {"status": "unavailable", "note": "OpenCode worker did not return a report brief."}
        parsed = _extract_json_object(completed.stdout)
        if not isinstance(parsed, dict):
            return {"status": "unavailable", "note": "OpenCode worker returned non-JSON output."}
        parsed["status"] = "ok"
        return parsed


class LocalComparableReportGenerator:
    def generate(
        self,
        *,
        company_name: str,
        prepared_for: str,
        prepared_by: str,
        design_cue: str,
        notes: str | None,
        subject: dict[str, Any],
        comparables: list[dict[str, Any]],
        design_preset: str | None = None,
        custom_design_text: str | None = None,
        selected_sections: list[str] | None = None,
        accent_color: str | None = None,
        logo_data_url: str | None = None,
        report_dir: str | Path | None = None,
        ai_brief: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        company = _clean_text(company_name) or "ParcelSignal"
        preset = _clean_text(design_preset) or _clean_text(design_cue) or "conservative appraisal"
        custom_design = _clean_text(custom_design_text)[:500]
        subject = _normalize_report_subject(subject)
        comparables = [_normalize_report_comparable(item) for item in comparables]
        selected = _normalize_selected_sections(selected_sections)
        ai_brief = ai_brief or {}
        logo = _safe_logo_data_url(logo_data_url)
        title = f"{company} Comparable Set Report"
        report_key = json.dumps(
            {
                "company_name": company,
                "prepared_for": prepared_for,
                "prepared_by": prepared_by,
                "design_cue": design_cue,
                "design_preset": preset,
                "custom_design_text": custom_design,
                "selected_sections": selected,
                "accent_color": _clean_text(accent_color),
                "logo": hashlib.sha256(logo.encode()).hexdigest()[:12] if logo else "",
                "subject": subject,
                "comparables": comparables,
            },
            sort_keys=True,
            default=str,
        )
        report_id = f"local-{hashlib.sha256(report_key.encode()).hexdigest()[:12]}"
        basename = f"{_slugify(company)}-comparable-set-{report_id[-6:]}"
        docx_filename = f"{basename}.docx"
        pdf_filename = f"{basename}.pdf"
        html_filename = f"{basename}.html"

        subject_lines = [
            f"Subject mode: {_subject_mode_label(subject)}",
            f"Location / market area: {subject.get('location') or subject.get('address') or 'Not provided'}",
            f"Municipality/community: {subject.get('municipality') or 'Not provided'}",
            f"Property use: {subject.get('property_type') or 'Not provided'}",
            f"Parcel size: {_format_number(subject.get('acres'))} acres" if subject.get('acres') is not None else "Parcel size: Not provided",
            f"Proposed units: {subject.get('proposed_units') if subject.get('proposed_units') is not None else 'Not provided'}",
            f"Implied density: {_subject_density(subject)}" if _subject_density(subject) else "Implied density: Not enough acreage/unit data",
        ]
        comparable_body = _grouped_comparable_evidence_body(comparables)
        development_body = _development_signal_body(subject, comparables)
        gaps_body = _verification_gaps_body(subject, comparables)

        sections = [
            {
                "key": "cover",
                "heading": _ai_section_title(ai_brief, "Cover"),
                "body": "\n".join(
                    [
                        title,
                        f"Subject: {_subject_cover_line(subject)}",
                        f"Prepared for: {_clean_text(prepared_for) or 'Not provided'}",
                        f"Prepared by: {_clean_text(prepared_by) or 'Not provided'}",
                        f"Report style: {preset}",
                        f"Generated: {date.today().isoformat()}",
                    ]
                ),
            },
            {
                "key": "subject",
                "heading": _ai_section_title(ai_brief, "Subject Summary"),
                "body": "\n".join(subject_lines),
            },
            {
                "key": "comparables",
                "heading": _ai_section_title(ai_brief, "Comparable Evidence"),
                "body": comparable_body,
            },
            {
                "key": "development",
                "heading": _ai_section_title(ai_brief, "Development Feasibility Signals"),
                "body": development_body,
            },
            {
                "key": "gaps",
                "heading": _ai_section_title(ai_brief, "Verification Gaps"),
                "body": gaps_body,
            },
            {
                "key": "notes",
                "heading": _ai_section_title(ai_brief, "Analyst Notes"),
                "body": _notes_body(notes, custom_design, ai_brief),
            },
            {
                "key": "verification",
                "heading": _ai_section_title(ai_brief, "Verification"),
                "body": DISCLAIMER_TEXT,
            },
        ]
        sections = _filter_sections(sections, selected)
        executive = _clean_text(ai_brief.get("executive_summary")) if isinstance(ai_brief, dict) else ""
        if executive:
            sections.insert(1, {"key": "executive", "heading": "Executive Summary", "body": executive})
        preview_text = f"{title}\n\n" + "\n\n".join(f"{section['heading']}\n{section['body']}" for section in sections) + "\n"
        requested_accent = _clean_text(accent_color)
        resolved_accent = (
            _safe_hex_color(requested_accent)
            if re.fullmatch(r"#?[0-9A-Fa-f]{6}", requested_accent)
            else _safe_hex_color(ai_brief.get("accent_color") if isinstance(ai_brief, dict) else None)
        )
        preview_cards = _report_metric_cards(ai_brief, subject, comparables)
        preview_callouts = _report_callouts(ai_brief, subject, comparables)
        layout_theme = _clean_text(ai_brief.get("layout_theme")) if isinstance(ai_brief, dict) else ""
        report_data = {
            "title": title,
            "company": company,
            "preset": preset,
            "prepared_for": _clean_text(prepared_for) or "Not provided",
            "prepared_by": _clean_text(prepared_by) or "Not provided",
            "generated": date.today().isoformat(),
            "accent": resolved_accent,
            "logo_data_url": logo,
            "subject_line": _subject_cover_line(subject),
            "effective_date": subject.get("effective_date"),
            "metric_cards": preview_cards,
            "callouts": preview_callouts,
            "subject_rows": _subject_report_rows(subject) if "subject" in selected else [],
            "groups": _grouped_comparable_views(comparables) if "comparables" in selected else [],
            "prose_sections": [section for section in sections if section.get("key") not in {"cover", "comparables"}],
            "notes": _clean_text(notes),
        }
        from .report_design import development_model, html_report, pdf_report, docx_report
        designed = development_model(report_data)
        report_html = html_report(designed)
        if report_dir is not None:
            report_path = Path(report_dir)
            report_path.mkdir(parents=True, exist_ok=True)
            (report_path / docx_filename).write_bytes(docx_report(designed))
            (report_path / pdf_filename).write_bytes(pdf_report(designed))
            (report_path / html_filename).write_text(report_html, encoding="utf-8")
        return {
            "report_id": report_id,
            "title": title,
            "sections": sections,
            "markdown": preview_text,
            "preview_text": preview_text,
            "preview_cards": preview_cards,
            "preview_callouts": preview_callouts,
            "layout_theme": layout_theme or preset,
            "accent_color": f"#{resolved_accent}",
            "filename": docx_filename,
            "download_url": f"/api/reports/download/{docx_filename}",
            "docx_filename": docx_filename,
            "docx_download_url": f"/api/reports/download/{docx_filename}",
            "pdf_filename": pdf_filename,
            "pdf_download_url": f"/api/reports/download/{pdf_filename}",
            "html": report_html,
            "html_filename": html_filename,
            "html_download_url": f"/api/reports/download/{html_filename}",
            "generator": "opencode-brief+local-html-pdf" if ai_brief.get("status") == "ok" else "local-html-pdf",
            "worker_status": ai_brief.get("status", "not_enabled") if isinstance(ai_brief, dict) else "not_enabled",
        }


def _normalize_report_subject(subject: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(subject or {})
    normalized["acres"] = _float_or_none(normalized.get("acres"))
    normalized["space_sqft"] = _float_or_none(normalized.get("space_sqft"))
    normalized["proposed_units"] = _int_or_none(normalized.get("proposed_units"))
    normalized["subject_mode"] = _clean_text(normalized.get("subject_mode")) or "market_area"
    return normalized


def _normalize_report_comparable(item: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(item or {})
    normalized["acres"] = _float_or_none(normalized.get("acres"))
    normalized["units"] = _int_or_none(normalized.get("units"))
    normalized["latest_sale_price"] = _int_or_none(normalized.get("latest_sale_price"))
    normalized["list_price"] = _int_or_none(normalized.get("list_price"))
    normalized["days_on_market"] = _int_or_none(normalized.get("days_on_market"))
    normalized["match_quality"] = _clean_text(normalized.get("match_quality")) or _infer_evidence_label(normalized, {})
    return normalized


def _subject_mode_label(subject: dict[str, Any]) -> str:
    mode = _clean_text(subject.get("subject_mode")).lower()
    if mode == "selected_parcel":
        return "Selected parcel / known PID"
    if mode == "hypothetical":
        return "Hypothetical development site"
    return "Market area / user-defined subject"


def _subject_density(subject: dict[str, Any]) -> str:
    acres = _float_or_none(subject.get("acres"))
    units = _float_or_none(subject.get("proposed_units"))
    if not acres or acres <= 0 or units is None:
        return ""
    return f"{_format_number(units / acres)} units/acre"


EVIDENCE_GROUP_ORDER = (
    "Density precedents",
    "Land sale candidates",
    "Development activity references",
    "Assessment/context-only evidence",
    "User-supplied MLS comparables",
)


def _is_user_mls(item: dict[str, Any]) -> bool:
    return _clean_text(item.get("source")).lower() == "user_mls" or bool(_clean_text(item.get("mls_number")))


def _evidence_group_label(item: dict[str, Any]) -> str:
    # User-supplied MLS records group on provenance before any quality keyword
    # so they never blend into the public-record evidence groups.
    if _is_user_mls(item):
        return "User-supplied MLS comparables"
    quality = _clean_text(item.get("match_quality")).lower()
    if "density precedent" in quality or _unit_availability_line(item):
        return "Density precedents"
    if "land sale" in quality:
        return "Land sale candidates"
    if "development activity" in quality:
        return "Development activity references"
    if "assessment" in quality or "context" in quality:
        return "Assessment/context-only evidence"
    if _class_token(item.get("property_type")) == "land" and item.get("latest_sale_price"):
        return "Land sale candidates"
    return "Assessment/context-only evidence"


def _grouped_comparable_evidence_body(comparables: list[dict[str, Any]]) -> str:
    if not comparables:
        return "No comparable records were supplied."
    grouped: dict[str, list[dict[str, Any]]] = {label: [] for label in EVIDENCE_GROUP_ORDER}
    for item in comparables:
        grouped.setdefault(_evidence_group_label(item), []).append(item)
    sections = []
    for label in EVIDENCE_GROUP_ORDER:
        items = grouped.get(label) or []
        if not items:
            continue
        lines = [label]
        lines.extend(_comparable_evidence_line(item, idx) for idx, item in enumerate(items, start=1))
        sections.append("\n".join(lines))
    return "\n\n".join(sections) if sections else "No comparable records were supplied."


def _comparable_evidence_line(item: dict[str, Any], idx: int) -> str:
    bits = [
        f"{idx}. {item.get('address') or item.get('location') or item.get('id')}: {item.get('match_quality') or 'review manually'}",
        f"score {item.get('score', 'n/a')}",
    ]
    if _is_user_mls(item):
        mls_bits = []
        if _clean_text(item.get("mls_number")):
            mls_bits.append(f"MLS# {_clean_text(item.get('mls_number'))}")
        if _int_or_none(item.get("list_price")):
            mls_bits.append(f"list ${_int_or_none(item.get('list_price')):,}")
        if _int_or_none(item.get("days_on_market")) is not None:
            mls_bits.append(f"DOM {_int_or_none(item.get('days_on_market'))}")
        bits.append("; ".join(mls_bits) if mls_bits else "user-supplied MLS record")
    sale = _sale_metric_line(item).strip("; ")
    if sale:
        bits.append(sale)
    unit_line = _unit_availability_line(item).strip("; ")
    if unit_line:
        bits.append(unit_line)
    reasons = "; ".join(str(reason) for reason in item.get("reasons", [])[:4])
    if reasons:
        bits.append(reasons)
    if item.get("distance_km") is not None:
        bits.append(f"distance {item.get('distance_km')} km")
    if item.get("adjustment_flags"):
        bits.append("flags: " + "; ".join(str(flag) for flag in item.get("adjustment_flags", [])[:4]))
    basis = _clean_text(item.get("qualification_basis")) or _clean_text(item.get("evidence_strength"))
    if basis:
        bits.append(basis)
    return "; ".join(bits)


def _development_signal_body(subject: dict[str, Any], comparables: list[dict[str, Any]]) -> str:
    lines = []
    density = _subject_density(subject)
    if density:
        lines.append(f"Subject density test: {density} based on supplied acreage and proposed units.")
    labels = {}
    for item in comparables:
        label = _clean_text(item.get("match_quality")) or "candidate"
        labels[label] = labels.get(label, 0) + 1
    if labels:
        lines.append("Evidence mix: " + "; ".join(f"{count} {label}" for label, count in sorted(labels.items())))
    development_refs = [item for item in comparables if _is_development_reference(item)]
    if development_refs:
        lines.append("Development references: " + "; ".join(_clean_text(item.get("address") or item.get("id")) for item in development_refs[:5]))
    unit_lines = [_unit_availability_line(item).strip("; ") for item in comparables if _unit_availability_line(item)]
    if unit_lines:
        lines.append("Permit-derived unit availability: " + "; ".join(unit_lines[:5]))
        permit_links = []
        for item in comparables:
            availability = item.get("development_unit_availability")
            if not isinstance(availability, dict):
                continue
            for permit in availability.get("permits", [])[:3]:
                if isinstance(permit, dict) and permit.get("open_data_url"):
                    permit_links.append(f"{permit.get('permit_number') or 'permit'} {permit.get('open_data_url')}")
        if permit_links:
            lines.append("Open-data permit linkbacks: " + "; ".join(permit_links[:8]))
    if not development_refs and not unit_lines:
        lines.append("No direct unit-entitled development precedent is confirmed in the selected comparable set.")
    land_sales = [item for item in comparables if _class_token(item.get("property_type")) == "land" and item.get("latest_sale_price")]
    if land_sales:
        lines.append("Land sale signals: " + "; ".join(_sale_metric_line(item).strip("; ") + (_clean_text(item.get("address")) and f" at {item.get('address')}") for item in land_sales[:5]))
    return "\n".join(lines)


def _verification_gaps_body(subject: dict[str, Any], comparables: list[dict[str, Any]]) -> str:
    gaps = [
        "Confirm zoning, future land-use designation, and development agreement/subdivision status before relying on density conclusions.",
        "Verify servicing, access/frontage, environmental/wetland constraints, and parcel boundary details against official sources.",
    ]
    if _class_token(subject.get("property_type")) == "land" and _float_or_none(subject.get("proposed_units")):
        gaps.append("Treat land sale candidates separately from density precedents unless unit entitlement evidence is present.")
    if any(_evidence_group_label(item) != "Density precedents" for item in comparables):
        gaps.append("Records without permit-derived units should not be used as density proof; treat them as land-sale, development-activity, or assessment context only.")
    if any("zoning" in flag.lower() or "entitlement" in flag.lower() for item in comparables for flag in item.get("adjustment_flags", [])):
        gaps.append("Selected records include explicit zoning/entitlement verification flags.")
    if any(_is_user_mls(item) for item in comparables):
        gaps.append(
            "This packet includes user-supplied MLS records imported by the report author under their own MLS "
            "licence. ParcelSignal has not verified them against the MLS system of record, and they are excluded "
            "from ParcelSignal open-data provenance."
        )
    coverage = coverage_for(subject.get("municipality"), subject.get("county"))
    gaps.extend(coverage.get("notes", []))
    if coverage.get("municipal_not_covered"):
        gaps.append(
            "Municipal coverage not yet available for the subject's area: "
            + ", ".join(coverage["municipal_not_covered"]).lower()
            + ". Absence of those signals in this packet is a coverage gap, not evidence of absence."
        )
    return "\n".join(f"- {gap}" for gap in gaps)


def _sale_metric_line(item: dict[str, Any]) -> str:
    price = _int_or_none(item.get("latest_sale_price"))
    date_value = _clean_text(item.get("latest_sale_date"))
    acres = _float_or_none(item.get("acres"))
    if not price:
        return ""
    parts = [f"sale ${price:,}"]
    if date_value:
        parts.append(date_value)
    if acres and acres > 0:
        parts.append(f"${price / acres:,.0f}/acre")
    implied = _float_or_none(item.get("implied_per_door"))
    if implied:
        parts.append(f"${implied:,.0f}/door")
    return "; ".join(parts) + "; "


def _unit_availability_line(item: dict[str, Any]) -> str:
    availability = item.get("development_unit_availability")
    if not isinstance(availability, dict):
        return ""
    units = _int_or_none(availability.get("units"))
    status = _clean_text(availability.get("status")) or "permit-linked"
    if not units:
        return f"unit availability: {status}; "
    permits = availability.get("permits") or []
    permit_bits = []
    for permit in permits[:2]:
        if not isinstance(permit, dict):
            continue
        number = _clean_text(permit.get("permit_number"))
        url = _clean_text(permit.get("open_data_url"))
        if number and url:
            permit_bits.append(f"{number} {url}")
        elif number:
            permit_bits.append(number)
    suffix = f" via {'; '.join(permit_bits)}" if permit_bits else ""
    return f"{units} {status} units{suffix}; "


def _format_number(value: Any) -> str:
    parsed = _float_or_none(value)
    if parsed is None:
        return "—"
    if abs(parsed - round(parsed)) < 0.05:
        return f"{parsed:,.0f}"
    return f"{parsed:,.1f}"



def _compact_report_payload(payload: dict[str, Any]) -> dict[str, Any]:
    comparables = payload.get("comparables") or []
    compact_comps = []
    for item in comparables[:10]:
        if isinstance(item, dict):
            compact_comps.append({
                "address": item.get("address") or item.get("location"),
                "score": item.get("score"),
                "class": item.get("property_type"),
                "units": item.get("units"),
                "assessed_value": item.get("assessed_value"),
                "reasons": (item.get("reasons") or [])[:4],
            })
    return {
        "company_name": _clean_text(payload.get("company_name"))[:120],
        "prepared_for": _clean_text(payload.get("prepared_for"))[:120],
        "design_preset": _clean_text(payload.get("design_preset") or payload.get("design_cue"))[:80],
        "custom_design_text": _clean_text(payload.get("custom_design_text"))[:500],
        "selected_sections": _normalize_selected_sections(payload.get("selected_sections")),
        "subject": payload.get("subject"),
        "comparables": compact_comps,
    }


def _extract_json_object(text: str) -> dict[str, Any] | None:
    candidate = text.strip()
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        parsed = json.loads(candidate[start:end + 1])
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _normalize_selected_sections(value: Any) -> list[str]:
    allowed = {"cover", "subject", "comparables", "development", "gaps", "notes", "verification"}
    default = ["cover", "subject", "comparables", "development", "gaps", "notes", "verification"]
    if not isinstance(value, list) or not value:
        return default
    cleaned = [_clean_text(item).lower() for item in value]
    return [item for item in cleaned if item in allowed] or default


def _filter_sections(sections: list[dict[str, str]], selected: list[str]) -> list[dict[str, str]]:
    key_by_heading = {
        "cover": "cover",
        "subject summary": "subject",
        "comparable evidence": "comparables",
        "development feasibility signals": "development",
        "verification gaps": "gaps",
        "analyst notes": "notes",
        "verification": "verification",
    }
    selected_set = set(selected)
    filtered = []
    for section in sections:
        explicit_key = _clean_text(section.get("key")).lower()
        if explicit_key in selected_set:
            filtered.append(section)
            continue
        heading = _clean_text(section.get("heading")).lower()
        canonical = key_by_heading.get(heading)
        if canonical is None:
            if "subject" in heading:
                canonical = "subject"
            elif "development" in heading or "feasibility" in heading:
                canonical = "development"
            elif "gap" in heading or "entitlement" in heading:
                canonical = "gaps"
            elif "comparable" in heading or "evidence" in heading:
                canonical = "comparables"
            elif "note" in heading or "design" in heading:
                canonical = "notes"
            elif "verification" in heading or "source" in heading:
                canonical = "verification"
            else:
                canonical = "cover"
        if canonical in selected_set:
            filtered.append(section)
    return filtered or sections


def _ai_section_title(ai_brief: dict[str, Any], fallback: str) -> str:
    titles = ai_brief.get("section_titles") if isinstance(ai_brief, dict) else None
    if isinstance(titles, dict):
        title = _clean_text(titles.get(fallback))
        if 2 <= len(title) <= 80:
            return title
    return fallback


def _notes_body(notes: str | None, custom_design: str, ai_brief: dict[str, Any]) -> str:
    parts = []
    if _clean_text(notes):
        parts.append(_clean_text(notes))
    if custom_design:
        parts.append(f"Design direction: {custom_design}")
    design_notes = _clean_text(ai_brief.get("design_notes")) if isinstance(ai_brief, dict) else ""
    if design_notes:
        parts.append(f"AI design brief: {design_notes}")
    return "\n".join(parts) if parts else "No additional notes supplied."


def _safe_hex_color(value: Any) -> str:
    text = _clean_text(value).lstrip("#")
    return text.upper() if re.fullmatch(r"[0-9A-Fa-f]{6}", text) else "1F4E79"


def _report_metric_cards(ai_brief: dict[str, Any], subject: dict[str, Any], comparables: list[dict[str, Any]]) -> list[dict[str, str]]:
    cards: list[dict[str, str]] = []
    raw_cards = ai_brief.get("metric_cards") if isinstance(ai_brief, dict) else None
    if isinstance(raw_cards, list):
        for raw in raw_cards[:4]:
            if not isinstance(raw, dict):
                continue
            label = _clean_text(raw.get("label"))[:42]
            value = _clean_text(raw.get("value"))[:48]
            if label and value:
                cards.append({"label": label, "value": value})
    if len(cards) >= 4:
        return cards[:4]
    permit_backed_units = 0
    permit_links = 0
    for item in comparables:
        availability = item.get("development_unit_availability")
        if isinstance(availability, dict):
            permit_backed_units += _int_or_none(availability.get("units")) or 0
            permits = availability.get("permits")
            if isinstance(permits, list):
                permit_links += len([permit for permit in permits if isinstance(permit, dict)])
    fallback = [
        {"label": "Comparable records", "value": _format_number(len(comparables))},
        {"label": "Subject density", "value": _subject_density(subject) or "Verify after entitlement review"},
        {"label": "Permit-backed units", "value": _format_number(permit_backed_units)},
        {"label": "Source linkbacks", "value": _format_number(permit_links)},
    ]
    for card in fallback:
        if len(cards) >= 4:
            break
        if not any(existing["label"].lower() == card["label"].lower() for existing in cards):
            cards.append(card)
    return cards[:4]


def _report_callouts(ai_brief: dict[str, Any], subject: dict[str, Any], comparables: list[dict[str, Any]]) -> list[str]:
    callouts: list[str] = []
    raw_callouts = ai_brief.get("callouts") if isinstance(ai_brief, dict) else None
    if isinstance(raw_callouts, list):
        for raw in raw_callouts[:3]:
            text = _clean_text(raw)[:150]
            if text:
                callouts.append(text)
    if callouts:
        return callouts[:3]
    density = _subject_density(subject)
    if density:
        callouts.append(f"Density lens: subject models at {density}; defend comparables with permit-derived or entitlement-backed unit evidence.")
    if comparables:
        strongest = comparables[0]
        address = _clean_text(strongest.get("address") or strongest.get("location")) or "top comparable"
        quality = _clean_text(strongest.get("match_quality")) or "highest-ranked comparable"
        callouts.append(f"Lead evidence: {address} is positioned as {quality}; verify sale, permit, zoning, and registry details before reliance.")
    callouts.append("Professional packet is generated from supplied facts only; no valuation conclusion is asserted without analyst review.")
    return callouts[:3]


def _hex_to_rgb_color(hex_color: str) -> RGBColor:
    clean = _safe_hex_color(hex_color)
    return RGBColor(int(clean[0:2], 16), int(clean[2:4], 16), int(clean[4:6], 16))


def _hex_to_reportlab_color(hex_color: str) -> colors.HexColor:
    return colors.HexColor(f"#{_safe_hex_color(hex_color)}")


def _docx_set_cell_shading(cell: Any, fill: str) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:fill"), _safe_hex_color(fill))
    tc_pr.append(shd)


def _docx_set_cell_border(cell: Any, color: str = "E5E7EB") -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    borders = OxmlElement("w:tcBorders")
    for edge in ("top", "left", "bottom", "right"):
        tag = OxmlElement(f"w:{edge}")
        tag.set(qn("w:val"), "single")
        tag.set(qn("w:sz"), "8")
        tag.set(qn("w:space"), "0")
        tag.set(qn("w:color"), _safe_hex_color(color))
        borders.append(tag)
    tc_pr.append(borders)


def _docx_add_text(parent: Any, text: str, *, bold: bool = False, size: int = 10, color: str = "374151") -> None:
    paragraph = parent.paragraphs[0] if getattr(parent, "paragraphs", None) else parent.add_paragraph()
    paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
    run = paragraph.add_run(text)
    run.bold = bold
    run.font.size = Pt(size)
    run.font.color.rgb = _hex_to_rgb_color(color)


def _write_docx_report(path: Path, *, title: str, sections: list[dict[str, str]], preset: str = "professional", accent_color: str = "1F4E79", metric_cards: list[dict[str, str]] | None = None, callouts: list[str] | None = None) -> None:
    accent = _safe_hex_color(accent_color)
    doc = Document()
    section = doc.sections[0]
    section.top_margin = Inches(0.45)
    section.bottom_margin = Inches(0.55)
    section.left_margin = Inches(0.55)
    section.right_margin = Inches(0.55)

    styles = doc.styles
    styles["Normal"].font.name = "Aptos"
    styles["Normal"].font.size = Pt(9.5)
    styles["Normal"].font.color.rgb = _hex_to_rgb_color("374151")
    styles["Title"].font.name = "Aptos Display"
    styles["Title"].font.size = Pt(26)
    styles["Title"].font.bold = True
    styles["Title"].font.color.rgb = _hex_to_rgb_color("FFFFFF")
    styles["Heading 1"].font.name = "Aptos Display"
    styles["Heading 1"].font.size = Pt(15)
    styles["Heading 1"].font.bold = True
    styles["Heading 1"].font.color.rgb = _hex_to_rgb_color(accent)

    cover = doc.add_table(rows=1, cols=2)
    cover.autofit = True
    cover_cells = cover.rows[0].cells
    for cell in cover_cells:
        _docx_set_cell_shading(cell, accent)
        _docx_set_cell_border(cell, accent)
    left, right = cover_cells
    title_para = left.paragraphs[0]
    title_para.style = styles["Title"]
    title_para.add_run(title)
    subtitle = left.add_paragraph()
    subtitle.add_run(f"{preset} · generated evidence packet").italic = True
    subtitle.runs[0].font.color.rgb = _hex_to_rgb_color("E5E7EB")
    subtitle.runs[0].font.size = Pt(10)
    seal = right.paragraphs[0]
    seal.alignment = WD_ALIGN_PARAGRAPH.CENTER
    seal_run = seal.add_run("PS\nEvidence packet")
    seal_run.bold = True
    seal_run.font.size = Pt(18)
    seal_run.font.color.rgb = _hex_to_rgb_color("FFFFFF")

    doc.add_paragraph()
    if metric_cards:
        table = doc.add_table(rows=1, cols=min(4, len(metric_cards)))
        table.autofit = True
        for idx, card in enumerate(metric_cards[:4]):
            cell = table.rows[0].cells[idx]
            _docx_set_cell_shading(cell, "F8FAF7")
            _docx_set_cell_border(cell)
            _docx_add_text(cell, _clean_text(card.get("label")).upper(), bold=True, size=7, color="6B7280")
            para = cell.add_paragraph()
            run = para.add_run(_clean_text(card.get("value")))
            run.bold = True
            run.font.size = Pt(16)
            run.font.color.rgb = _hex_to_rgb_color(accent)
        doc.add_paragraph()

    if callouts:
        h = doc.add_paragraph("Analyst callouts")
        h.style = styles["Heading 1"]
        for callout in callouts[:3]:
            p = doc.add_paragraph(style="Intense Quote")
            run = p.add_run(_clean_text(callout))
            run.font.size = Pt(9.5)
            run.font.color.rgb = _hex_to_rgb_color("374151")

    for section_data in sections:
        heading = doc.add_paragraph(str(section_data.get("heading", "")))
        heading.style = styles["Heading 1"]
        for line in str(section_data.get("body", "")).split("\n"):
            if not line.strip():
                continue
            p = doc.add_paragraph()
            p.paragraph_format.space_after = Pt(5)
            run = p.add_run(line.strip())
            run.font.size = Pt(9.5)
            run.font.color.rgb = _hex_to_rgb_color("374151")
    doc.save(path)


def _safe_logo_data_url(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) > 400_000:
        return ""
    if re.fullmatch(r"data:image/(png|jpeg|jpg|gif|webp);base64,[A-Za-z0-9+/=]+", text):
        return text
    return ""


def _safe_link_url(value: Any) -> str:
    text = _clean_text(value)
    return text if re.match(r"^https?://", text, re.IGNORECASE) else ""


_URL_PATTERN = re.compile(r"(https?://[^\s;,<>)\"']+)")


def _linkify_html(text: str) -> str:
    escaped = html_escape(text)
    return _URL_PATTERN.sub(r'<a href="\1" target="_blank" rel="noreferrer">\1</a>', escaped)


def _linkify_reportlab(text: str, accent_hex: str) -> str:
    escaped = xml_escape(text)
    return _URL_PATTERN.sub(lambda m: f'<a href="{m.group(1)}" color="{accent_hex}"><u>{m.group(1)}</u></a>', escaped)


def _format_money(value: Any) -> str:
    parsed = _float_or_none(value)
    if parsed is None:
        return "—"
    return f"${parsed:,.0f}"


def _company_monogram(value: Any) -> str:
    words = [word for word in _clean_text(value).split() if word]
    return "".join(word[0] for word in words[:2]).upper() or "PS"


def _subject_cover_line(subject: dict[str, Any]) -> str:
    location = _clean_text(subject.get("location") or subject.get("address"))
    if location and re.fullmatch(r"[\d\s-]{6,14}", location) and len(re.sub(r"\D", "", location)) >= 6:
        location = f"PID {location}"
    bits = [location or "Subject not specified", _clean_text(subject.get("municipality")), _clean_text(subject.get("property_type"))]
    seen: set[str] = set()
    unique_bits = []
    for bit in bits:
        if bit and bit.lower() not in seen:
            seen.add(bit.lower())
            unique_bits.append(bit)
    return " · ".join(unique_bits)


def _subject_report_rows(subject: dict[str, Any]) -> list[tuple[str, str]]:
    return [
        ("Subject mode", _subject_mode_label(subject)),
        ("Location / market area", _clean_text(subject.get("location") or subject.get("address")) or "Not provided"),
        ("Municipality / community", _clean_text(subject.get("municipality")) or "Not provided"),
        ("Property use", _clean_text(subject.get("property_type")) or "Not provided"),
        ("Parcel size", f"{_format_number(subject.get('acres'))} acres" if subject.get("acres") is not None else "Not provided"),
        ("Building area", f"{_format_number(subject.get('space_sqft'))} sf" if subject.get("space_sqft") is not None else "Not provided"),
        ("Proposed units", _format_number(subject.get("proposed_units")) if subject.get("proposed_units") is not None else "Not provided"),
        ("Implied density", _subject_density(subject) or "Not enough acreage/unit data"),
    ]


def _comparable_report_view(item: dict[str, Any], idx: int) -> dict[str, Any]:
    price = _int_or_none(item.get("latest_sale_price"))
    acres = _float_or_none(item.get("acres"))
    availability = item.get("development_unit_availability")
    availability = availability if isinstance(availability, dict) else {}
    units = _int_or_none(availability.get("units")) or _int_or_none(item.get("denominator_units")) or _int_or_none(item.get("units"))
    unit_status = _clean_text(availability.get("status")).replace("-", " ") if availability else ("property units" if _int_or_none(item.get("units")) else "")
    per_door = _float_or_none(item.get("implied_per_door"))
    if per_door is None and price and units:
        per_door = price / units
    per_acre = (price / acres) if price and acres and acres > 0 else None
    adjusted = _int_or_none(item.get("time_adjusted_price"))
    sale_flags = item.get("latest_sale_validity")
    if isinstance(sale_flags, str):
        sale_flags = [flag.strip() for flag in sale_flags.split(",") if flag.strip()]
    elif not isinstance(sale_flags, list):
        sale_flags = []
    permits = []
    for permit in (availability.get("permits") or [])[:4]:
        if not isinstance(permit, dict):
            continue
        permits.append({
            "label": _clean_text(permit.get("permit_number")) or _clean_text(permit.get("dataset_id")) or "permit evidence",
            "url": _safe_link_url(permit.get("open_data_url")),
            "units": _int_or_none(permit.get("units")),
            "issued": _clean_text(permit.get("issued")),
        })
    return {
        "idx": idx,
        "address": _clean_text(item.get("address") or item.get("location") or item.get("id")) or "Unnamed record",
        "pid": _clean_text(item.get("pid") or item.get("id")),
        "place": " · ".join(bit for bit in (_clean_text(item.get("community")), _clean_text(item.get("municipality"))) if bit),
        "property_type": _clean_text(item.get("property_type")),
        "score": item.get("score"),
        "distance_km": _float_or_none(item.get("distance_km")),
        "sale_price": price,
        "sale_date": _clean_text(item.get("latest_sale_date"))[:10],
        "sale_flags": [str(flag).replace("_", " ") for flag in sale_flags][:4],
        "adjusted_price": adjusted if adjusted and adjusted != price else None,
        "adjustment_factor": _float_or_none(item.get("time_adjustment_factor")),
        "assessed": _int_or_none(item.get("assessed_value")),
        "acres": acres,
        "space_sqft": _float_or_none(item.get("space_sqft")),
        "units": units,
        "unit_status": unit_status,
        "per_door": per_door,
        "per_acre": per_acre,
        "reasons": [str(reason) for reason in (item.get("reasons") or [])[:6]],
        "adjustment_flags": [str(flag) for flag in (item.get("adjustment_flags") or [])[:4]],
        "basis": _clean_text(item.get("qualification_basis")) or _clean_text(item.get("evidence_strength")) or _clean_text(item.get("match_quality")),
        "source": _comp_source_text(item),
        "permits": permits,
        "is_user_mls": _is_user_mls(item),
        "mls_number": _clean_text(item.get("mls_number")),
        "list_price": _int_or_none(item.get("list_price")),
        "days_on_market": _int_or_none(item.get("days_on_market")),
        "remarks": _clean_text(item.get("agent_remarks"))[:600],
        "appraiser_note": _clean_text(item.get("appraiser_note")),
    }


def _comp_source_text(item: dict[str, Any]) -> str:
    if _is_user_mls(item):
        mls_number = _clean_text(item.get("mls_number"))
        suffix = f" (MLS# {mls_number})" if mls_number else ""
        return f"User-supplied MLS data{suffix} — not from public open-data sources"
    return _clean_text(item.get("source"))


def _grouped_comparable_views(comparables: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in comparables:
        grouped.setdefault(_evidence_group_label(item), []).append(item)
    groups: list[dict[str, Any]] = []
    idx = 0
    ordered_labels = [label for label in EVIDENCE_GROUP_ORDER if label in grouped]
    ordered_labels.extend(label for label in grouped if label not in EVIDENCE_GROUP_ORDER)
    for label in ordered_labels:
        views = []
        for item in grouped[label]:
            idx += 1
            views.append(_comparable_report_view(item, idx))
        groups.append({"label": label, "comps": views})
    return groups


def _comp_metric_pairs(comp: dict[str, Any]) -> list[tuple[str, str]]:
    sale = _format_money(comp.get("sale_price"))
    if comp.get("sale_date"):
        sale = f"{sale} · {comp['sale_date']}" if comp.get("sale_price") else comp["sale_date"]
    adjusted = "—"
    if comp.get("adjusted_price"):
        adjusted = _format_money(comp["adjusted_price"])
        if comp.get("adjustment_factor"):
            adjusted += f" (×{comp['adjustment_factor']:.2f})"
    units = "—"
    if comp.get("units"):
        units = f"{_format_number(comp['units'])} {comp.get('unit_status') or 'units'}".strip()
    elif comp.get("unit_status"):
        units = comp["unit_status"]
    scale = " · ".join(bit for bit in (
        f"{_format_number(comp['acres'])} ac" if comp.get("acres") else "",
        f"{_format_number(comp['space_sqft'])} sf" if comp.get("space_sqft") else "",
    ) if bit) or "—"
    pairs = [
        ("Last sale", sale),
        ("Time-adjusted", adjusted),
        ("Assessed", _format_money(comp.get("assessed"))),
        ("$ / door", f"{_format_money(comp['per_door'])}/door" if comp.get("per_door") else "—"),
        ("$ / acre", f"{_format_money(comp['per_acre'])}/acre" if comp.get("per_acre") else "—"),
        ("Units", units),
        ("Scale", scale),
        ("Distance", f"{_format_number(comp['distance_km'])} km" if comp.get("distance_km") is not None else "—"),
    ]
    if comp.get("is_user_mls"):
        pairs.extend([
            ("List price", _format_money(comp.get("list_price"))),
            ("Days on market", _format_number(comp["days_on_market"]) if comp.get("days_on_market") is not None else "—"),
        ])
    return pairs


_REPORT_HTML_CSS = """
:root { --accent: __ACCENT__; --ink: #1f2937; --muted: #6b7280; --line: #e5e7eb; --paper: #f8faf7; }
* { box-sizing: border-box; }
body { margin: 0; background: #eef1ee; color: var(--ink); font: 13px/1.55 -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; }
.report { background: white; margin: 0 auto; max-width: 8.5in; padding: 0.65in 0.6in; }
a { color: var(--accent); }
h2 { border-bottom: 2px solid var(--accent); color: var(--accent); font-size: 17px; letter-spacing: -0.01em; margin: 28px 0 12px; padding-bottom: 6px; }
.cover { background: var(--accent); border-radius: 14px; color: white; display: flex; gap: 18px; align-items: center; padding: 26px 24px; }
.cover-logo { background: white; border-radius: 10px; max-height: 72px; max-width: 130px; object-fit: contain; padding: 6px; }
.cover-monogram { align-items: center; background: rgba(255,255,255,0.16); border: 1px solid rgba(255,255,255,0.35); border-radius: 12px; display: inline-flex; flex: 0 0 auto; font-size: 26px; font-weight: 800; height: 64px; justify-content: center; letter-spacing: -0.04em; width: 64px; }
.cover-copy .eyebrow { font-size: 10px; font-weight: 800; letter-spacing: 0.14em; opacity: 0.85; text-transform: uppercase; }
.cover-copy h1 { font-size: 26px; letter-spacing: -0.02em; line-height: 1.1; margin: 6px 0 8px; }
.cover-subject { background: rgba(255,255,255,0.14); border: 1px solid rgba(255,255,255,0.28); border-radius: 8px; display: inline-block; font-size: 13.5px; font-weight: 700; margin: 0 0 8px; padding: 5px 10px; }
.cover-meta { font-size: 12px; margin: 0; opacity: 0.9; }
.metrics { display: grid; gap: 10px; grid-template-columns: repeat(4, minmax(0, 1fr)); margin-top: 16px; }
.metric { background: var(--paper); border: 1px solid var(--line); border-radius: 10px; padding: 10px 12px; }
.metric span { color: var(--muted); display: block; font-size: 9.5px; font-weight: 800; letter-spacing: 0.06em; text-transform: uppercase; }
.metric strong { display: block; font-size: 16px; margin-top: 4px; }
.callouts { display: grid; gap: 8px; margin-top: 12px; }
.callout { background: var(--paper); border-left: 4px solid var(--accent); border-radius: 8px; margin: 0; padding: 9px 12px; }
table.kv { border-collapse: collapse; width: 100%; }
table.kv th { color: var(--muted); font-weight: 700; padding: 6px 14px 6px 0; text-align: left; vertical-align: top; white-space: nowrap; width: 200px; }
table.kv td { padding: 6px 0; }
table.kv tr + tr th, table.kv tr + tr td { border-top: 1px solid var(--line); }
.group-title { color: var(--ink); font-size: 14px; margin: 18px 0 8px; }
.group-title span { color: var(--muted); font-weight: 600; }
.comp { border: 1px solid var(--line); border-radius: 12px; break-inside: avoid; margin-bottom: 12px; padding: 14px; page-break-inside: avoid; }
.comp-head { align-items: baseline; display: flex; gap: 10px; }
.comp-idx { background: var(--accent); border-radius: 999px; color: white; flex: 0 0 auto; font-size: 11px; font-weight: 800; padding: 2px 9px; }
.comp-title { flex: 1; min-width: 0; }
.comp-title h4 { font-size: 14px; margin: 0; }
.comp-title p { color: var(--muted); font-size: 11.5px; margin: 2px 0 0; }
.comp-score { color: var(--accent); flex: 0 0 auto; font-size: 12px; font-weight: 800; }
.comp-metrics { display: grid; gap: 8px 12px; grid-template-columns: repeat(4, minmax(0, 1fr)); margin-top: 10px; }
.comp-metrics span { color: var(--muted); display: block; font-size: 9.5px; font-weight: 800; letter-spacing: 0.05em; text-transform: uppercase; }
.comp-metrics strong { font-size: 12.5px; font-weight: 700; }
.comp-basis { color: var(--muted); font-size: 12px; margin: 10px 0 0; }
.comp-tags { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 9px; }
.tag { background: var(--paper); border: 1px solid var(--line); border-radius: 999px; font-size: 10.5px; padding: 2px 8px; }
.tag.warn { background: #fef7ec; border-color: #f2dcb8; color: #8a5a16; }
.tag.mls { background: #eef4fb; border-color: #c7d9f0; color: #2a5285; font-weight: 700; }
.permits { border-top: 1px dashed var(--line); margin-top: 10px; padding-top: 8px; }
.permits-title { color: var(--muted); font-size: 9.5px; font-weight: 800; letter-spacing: 0.05em; text-transform: uppercase; }
.permits ul { margin: 6px 0 0; padding-left: 18px; }
.permits li { font-size: 12px; margin-bottom: 3px; overflow-wrap: anywhere; }
.permit-url { color: var(--muted); display: block; font-size: 10px; overflow-wrap: anywhere; }
.comp-source { color: var(--muted); font-size: 10.5px; margin: 8px 0 0; }
.prose p { margin: 0 0 7px; overflow-wrap: anywhere; }
.signoff-grid { display: grid; gap: 16px; grid-template-columns: repeat(3, minmax(0, 1fr)); margin-top: 8px; }
.signoff-grid span { color: var(--muted); display: block; font-size: 9.5px; font-weight: 800; letter-spacing: 0.05em; text-transform: uppercase; }
.signoff-grid strong { border-bottom: 1px solid var(--ink); display: block; font-size: 13px; min-height: 26px; padding-top: 8px; }
.report-foot { border-top: 1px solid var(--line); color: var(--muted); font-size: 10.5px; margin-top: 26px; padding-top: 10px; }
@media (max-width: 640px) { .report { padding: 18px 14px; } .metrics, .comp-metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); } .cover { flex-direction: column; align-items: flex-start; } }
@page { size: letter; margin: 0.45in; }
@media print { body { background: white; } .report { max-width: none; padding: 0; } .cover { border-radius: 8px; -webkit-print-color-adjust: exact; print-color-adjust: exact; } }
""".strip()


def _render_html_comp(comp: dict[str, Any]) -> str:
    esc = html_escape
    meta_bits = [bit for bit in (f"PID {comp['pid']}" if comp.get("pid") else "", comp.get("place", ""), comp.get("property_type", "")) if bit]
    metric_cells = "".join(f"<div><span>{esc(label)}</span><strong>{esc(value)}</strong></div>" for label, value in _comp_metric_pairs(comp))
    tags = ""
    if comp.get("is_user_mls"):
        mls_label = f"User-supplied MLS · {comp['mls_number']}" if comp.get("mls_number") else "User-supplied MLS"
        tags += f'<span class="tag mls">{esc(mls_label)}</span>'
    tags += "".join(f'<span class="tag">{esc(reason)}</span>' for reason in comp.get("reasons", []))
    tags += "".join(f'<span class="tag warn">{esc(flag)}</span>' for flag in comp.get("adjustment_flags", []))
    tags += "".join(f'<span class="tag warn">{esc(flag)}</span>' for flag in comp.get("sale_flags", []))
    permit_items = []
    for permit in comp.get("permits", []):
        label = esc(permit.get("label") or "permit evidence")
        details = " · ".join(bit for bit in (
            f"{_format_number(permit['units'])} units" if permit.get("units") else "",
            f"issued {permit['issued']}" if permit.get("issued") else "",
        ) if bit)
        suffix = f" — {esc(details)}" if details else ""
        if permit.get("url"):
            url = esc(permit["url"], quote=True)
            permit_items.append(f'<li><a href="{url}" target="_blank" rel="noreferrer">{label}</a>{suffix}<span class="permit-url">{esc(permit["url"])}</span></li>')
        else:
            permit_items.append(f"<li>{label}{suffix}</li>")
    permits_html = f'<div class="permits"><span class="permits-title">Permit evidence — live open-data links</span><ul>{"".join(permit_items)}</ul></div>' if permit_items else ""
    score_html = f'<span class="comp-score">Score {esc(str(comp["score"]))}</span>' if comp.get("score") is not None else ""
    basis_html = f'<p class="comp-basis">{esc(comp["basis"])}</p>' if comp.get("basis") else ""
    remarks_html = f'<p class="comp-basis">Agent remarks: {esc(comp["remarks"])}</p>' if comp.get("remarks") else ""
    tags_html = f'<div class="comp-tags">{tags}</div>' if tags else ""
    source_html = f'<p class="comp-source">Source: {esc(comp["source"])}</p>' if comp.get("source") else ""
    return (
        f'<article class="comp"><div class="comp-head"><span class="comp-idx">{comp["idx"]}</span>'
        f'<div class="comp-title"><h4>{esc(comp["address"])}</h4><p>{esc(" · ".join(meta_bits))}</p></div>{score_html}</div>'
        f'<div class="comp-metrics">{metric_cells}</div>{basis_html}{remarks_html}{tags_html}{permits_html}{source_html}</article>'
    )


def _render_html_report(data: dict[str, Any]) -> str:
    esc = html_escape
    accent = f"#{_safe_hex_color(data.get('accent'))}"
    logo = _safe_logo_data_url(data.get("logo_data_url"))
    company = _clean_text(data.get("company")) or "ParcelSignal"
    if logo:
        brand = f'<img class="cover-logo" src="{logo}" alt="{esc(company)} logo" />'
    else:
        brand = f'<span class="cover-monogram">{esc(_company_monogram(company))}</span>'
    parts: list[str] = []
    parts.append(
        f'<header class="cover"><div class="cover-brand">{brand}</div><div class="cover-copy">'
        f'<span class="eyebrow">Comparable evidence packet</span><h1>{esc(str(data["title"]))}</h1>'
        + (f'<p class="cover-subject">Subject · {esc(str(data["subject_line"]))}</p>' if data.get("subject_line") else "")
        + f'<p class="cover-meta">Prepared for {esc(str(data["prepared_for"]))} · Prepared by {esc(str(data["prepared_by"]))} · Generated {esc(str(data["generated"]))} · {esc(str(data["preset"]))}</p>'
        f"</div></header>"
    )
    cards = data.get("metric_cards") or []
    if cards:
        cells = "".join(f'<div class="metric"><span>{esc(str(card.get("label", "")))}</span><strong>{esc(str(card.get("value", "")))}</strong></div>' for card in cards[:4])
        parts.append(f'<section class="metrics">{cells}</section>')
    callouts = data.get("callouts") or []
    if callouts:
        cells = "".join(f'<p class="callout">{esc(str(callout))}</p>' for callout in callouts[:3])
        parts.append(f'<section class="callouts">{cells}</section>')
    if data.get("subject_rows"):
        rows = "".join(f"<tr><th>{esc(label)}</th><td>{esc(value)}</td></tr>" for label, value in data["subject_rows"])
        parts.append(f'<section><h2>Subject summary</h2><table class="kv">{rows}</table></section>')
    groups = data.get("groups") or []
    if groups:
        group_parts = ["<section><h2>Comparable evidence</h2>"]
        for group in groups:
            group_parts.append(f'<h3 class="group-title">{esc(group["label"])} <span>({len(group["comps"])})</span></h3>')
            group_parts.extend(_render_html_comp(comp) for comp in group["comps"])
        group_parts.append("</section>")
        parts.append("".join(group_parts))
    for section in data.get("prose_sections") or []:
        if _clean_text(section.get("key")) == "subject" and data.get("subject_rows"):
            continue
        heading = esc(str(section.get("heading", "")))
        lines = [line.strip() for line in str(section.get("body", "")).split("\n") if line.strip()]
        body_html = "".join(f"<p>{_linkify_html(line)}</p>" for line in lines)
        parts.append(f'<section class="prose"><h2>{heading}</h2>{body_html}</section>')
    parts.append(
        '<section class="signoff"><h2>Sign-off</h2><div class="signoff-grid">'
        f'<div><span>Prepared by</span><strong>{esc(str(data["prepared_by"]))}</strong></div>'
        '<div><span>Signature</span><strong>&nbsp;</strong></div>'
        '<div><span>Date</span><strong>&nbsp;</strong></div></div></section>'
    )
    parts.append(f'<footer class="report-foot">Generated by ParcelSignal on {esc(str(data["generated"]))}. Permit links open the open-data source query used as evidence. Verify all details against the applicable official source before relying on them.</footer>')
    css = _REPORT_HTML_CSS.replace("__ACCENT__", accent)
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8" />'
        '<meta name="viewport" content="width=device-width, initial-scale=1" />'
        f"<title>{esc(str(data['title']))}</title><style>{css}</style></head>"
        f'<body><main class="report">{"".join(parts)}</main></body></html>'
    )


def _reportlab_logo(data_url: Any) -> RLImage | None:
    logo = _safe_logo_data_url(data_url)
    if not logo:
        return None
    try:
        _, encoded = logo.split(",", 1)
        raw = base64.b64decode(encoded)
        image = RLImage(io.BytesIO(raw))
        max_dim = 0.85 * inch
        scale = min(max_dim / image.imageWidth, max_dim / image.imageHeight, 1.0)
        image.drawWidth = image.imageWidth * scale
        image.drawHeight = image.imageHeight * scale
        return image
    except Exception:
        return None


def _write_pdf_report(path: Path, data: dict[str, Any]) -> None:
    accent_hex = f"#{_safe_hex_color(data.get('accent'))}"
    accent = colors.HexColor(accent_hex)
    muted = colors.HexColor("#6B7280")
    ink = colors.HexColor("#1F2937")
    line = colors.HexColor("#E5E7EB")
    paper = colors.HexColor("#F8FAF7")
    doc = SimpleDocTemplate(str(path), pagesize=LETTER, rightMargin=0.55 * inch, leftMargin=0.55 * inch, topMargin=0.55 * inch, bottomMargin=0.55 * inch, title=str(data.get("title") or "Comparable Set Report"))
    base = getSampleStyleSheet()
    styles = {
        "cover_title": ParagraphStyle("cover_title", parent=base["Title"], fontName="Helvetica-Bold", fontSize=22, leading=25, textColor=colors.white, alignment=TA_LEFT, spaceAfter=6),
        "cover_subtitle": ParagraphStyle("cover_subtitle", parent=base["BodyText"], fontSize=9.5, leading=13, textColor=colors.HexColor("#E5E7EB")),
        "section": ParagraphStyle("section", parent=base["Heading2"], fontName="Helvetica-Bold", fontSize=14, leading=17, textColor=accent, spaceBefore=14, spaceAfter=6),
        "group": ParagraphStyle("group", parent=base["Heading3"], fontName="Helvetica-Bold", fontSize=11.5, leading=14, textColor=ink, spaceBefore=10, spaceAfter=4),
        "body": ParagraphStyle("body", parent=base["BodyText"], fontSize=9.5, leading=13.5, textColor=ink, spaceAfter=5),
        "comp_title": ParagraphStyle("comp_title", parent=base["BodyText"], fontName="Helvetica-Bold", fontSize=10.5, leading=13, textColor=ink),
        "comp_meta": ParagraphStyle("comp_meta", parent=base["BodyText"], fontSize=8.5, leading=11, textColor=muted),
        "metric_label": ParagraphStyle("metric_label", parent=base["BodyText"], fontName="Helvetica-Bold", fontSize=7, leading=9, textColor=muted, alignment=TA_CENTER),
        "cell_label": ParagraphStyle("cell_label", parent=base["BodyText"], fontName="Helvetica-Bold", fontSize=6.5, leading=8.5, textColor=muted),
        "cell_value": ParagraphStyle("cell_value", parent=base["BodyText"], fontName="Helvetica-Bold", fontSize=9, leading=11.5, textColor=ink),
        "tagline": ParagraphStyle("tagline", parent=base["BodyText"], fontSize=8, leading=11, textColor=muted, spaceBefore=3),
        "permit": ParagraphStyle("permit", parent=base["BodyText"], fontSize=8.5, leading=11.5, textColor=ink, leftIndent=8, spaceBefore=2),
        "callout": ParagraphStyle("callout", parent=base["BodyText"], fontSize=9.5, leading=13.5, textColor=ink, leftIndent=6),
        "foot": ParagraphStyle("foot", parent=base["BodyText"], fontSize=7.5, leading=10, textColor=muted, spaceBefore=10),
        "legal": ParagraphStyle("legal", parent=base["BodyText"], fontSize=8, leading=11, textColor=ink),
    }
    story: list[Any] = []

    cover_copy = [Paragraph(xml_escape(str(data.get("title", ""))), styles["cover_title"])]
    if data.get("subject_line"):
        cover_copy.append(Paragraph(f"<b>Subject · {xml_escape(str(data['subject_line']))}</b>", ParagraphStyle("cover_subject", parent=styles["cover_subtitle"], fontSize=11, leading=14, textColor=colors.white, spaceAfter=4)))
    cover_copy.append(Paragraph(xml_escape(f"Prepared for {data.get('prepared_for')} · Prepared by {data.get('prepared_by')} · Generated {data.get('generated')} · {data.get('preset')}"), styles["cover_subtitle"]))
    logo = _reportlab_logo(data.get("logo_data_url"))
    if logo is not None:
        cover = Table([[logo, cover_copy]], colWidths=[1.15 * inch, 5.75 * inch])
    else:
        seal = Paragraph(f"<b>{xml_escape(_company_monogram(data.get('company')))}</b><br/><font size='7.5'>EVIDENCE PACKET</font>", ParagraphStyle("seal", parent=styles["cover_subtitle"], alignment=TA_CENTER, fontSize=15, leading=18))
        cover = Table([[cover_copy, seal]], colWidths=[5.75 * inch, 1.15 * inch])
    cover.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), accent),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 16),
        ("RIGHTPADDING", (0, 0), (-1, -1), 16),
        ("TOPPADDING", (0, 0), (-1, -1), 15),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 15),
    ]))
    story.extend([cover, Spacer(1, 14)])

    metric_cards = data.get("metric_cards") or []
    if metric_cards:
        row = [
            Paragraph(f"{xml_escape(_clean_text(card.get('label')).upper())}<br/><br/><font size='15'><b>{xml_escape(_clean_text(card.get('value')))}</b></font>", styles["metric_label"])
            for card in metric_cards[:4]
        ]
        metrics = Table([row], colWidths=[(7.0 / max(1, len(row))) * inch] * len(row))
        metrics.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), paper),
            ("BOX", (0, 0), (-1, -1), 0.6, line),
            ("INNERGRID", (0, 0), (-1, -1), 0.6, line),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 11),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 11),
        ]))
        story.extend([metrics, Spacer(1, 10)])

    for callout in (data.get("callouts") or [])[:3]:
        block = Table([[Paragraph(xml_escape(_clean_text(callout)), styles["callout"])]], colWidths=[7.0 * inch])
        block.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), paper),
            ("LINEBEFORE", (0, 0), (0, 0), 4, accent),
            ("BOX", (0, 0), (-1, -1), 0.5, line),
            ("LEFTPADDING", (0, 0), (-1, -1), 10),
            ("RIGHTPADDING", (0, 0), (-1, -1), 10),
            ("TOPPADDING", (0, 0), (-1, -1), 7),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ]))
        story.extend([block, Spacer(1, 5)])

    subject_rows = data.get("subject_rows") or []
    if subject_rows:
        story.append(Paragraph("Subject Summary", styles["section"]))
        table = Table(
            [[Paragraph(f"<b>{xml_escape(label)}</b>", styles["comp_meta"]), Paragraph(xml_escape(value), styles["body"])] for label, value in subject_rows],
            colWidths=[1.9 * inch, 5.1 * inch],
        )
        table.setStyle(TableStyle([
            ("LINEBELOW", (0, 0), (-1, -2), 0.4, line),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.append(table)

    groups = data.get("groups") or []
    if groups:
        story.append(Paragraph("Comparable Evidence", styles["section"]))
        for group in groups:
            story.append(Paragraph(f"{xml_escape(group['label'])} ({len(group['comps'])})", styles["group"]))
            for comp in group["comps"]:
                story.append(KeepTogether(_pdf_comp_block(comp, styles, accent_hex, line, paper)))

    for section in data.get("prose_sections") or []:
        if _clean_text(section.get("key")) == "subject" and subject_rows:
            continue
        story.append(Paragraph(xml_escape(str(section.get("heading", ""))), styles["section"]))
        for body_line in str(section.get("body", "")).split("\n"):
            if body_line.strip():
                story.append(Paragraph(_linkify_reportlab(body_line.strip(), accent_hex), styles["body"]))

    story.append(Paragraph("Sign-off", styles["section"]))
    signoff = Table(
        [
            [Paragraph("<b>PREPARED BY</b>", styles["cell_label"]), Paragraph("<b>SIGNATURE</b>", styles["cell_label"]), Paragraph("<b>DATE</b>", styles["cell_label"])],
            [Paragraph(xml_escape(str(data.get("prepared_by", ""))), styles["body"]), Paragraph("&nbsp;", styles["body"]), Paragraph("&nbsp;", styles["body"])],
        ],
        colWidths=[2.33 * inch] * 3,
    )
    signoff.setStyle(TableStyle([
        ("LINEBELOW", (0, 1), (-1, 1), 0.8, ink),
        ("TOPPADDING", (0, 1), (-1, 1), 10),
        ("BOTTOMPADDING", (0, 1), (-1, 1), 8),
    ]))
    story.append(signoff)
    story.append(Paragraph(xml_escape(f"Generated by ParcelSignal on {data.get('generated')}. Permit links open the open-data source query used as evidence."), styles["foot"]))
    legal_notice = Table(
        [[Paragraph(
            "<b>LEGAL DISCLAIMER</b><br/>This report is for informational purposes only and is not legal, financial, appraisal, surveying, or planning advice. Verify material information with the applicable official source before relying on it.",
            styles["legal"],
        )]],
        colWidths=[7.0 * inch],
        hAlign="LEFT",
        spaceBefore=10,
    )
    legal_notice.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), paper),
        ("BOX", (0, 0), (-1, -1), 0.6, accent),
        ("LINEABOVE", (0, 0), (-1, 0), 2, accent),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 9),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
    ]))
    story.append(legal_notice)
    doc.build(story)


def _pdf_comp_block(comp: dict[str, Any], styles: dict[str, ParagraphStyle], accent_hex: str, line: colors.Color, paper: colors.Color) -> list[Any]:
    meta_bits = [bit for bit in (f"PID {comp['pid']}" if comp.get("pid") else "", comp.get("place", ""), comp.get("property_type", "")) if bit]
    header_bits = [f"{comp['idx']}. {comp['address']}"]
    if comp.get("score") is not None:
        header_bits.append(f"score {comp['score']}")
    rows: list[list[Any]] = [[
        Paragraph(xml_escape(" — ".join(header_bits)), styles["comp_title"]),
    ]]
    if meta_bits:
        rows.append([Paragraph(xml_escape(" · ".join(meta_bits)), styles["comp_meta"])])
    pairs = _comp_metric_pairs(comp)
    metric_rows = [pairs[:4], pairs[4:]]
    for chunk in metric_rows:
        cells = [Paragraph(f"{xml_escape(label.upper())}<br/><font size='9' color='#1F2937'><b>{xml_escape(value)}</b></font>", styles["cell_label"]) for label, value in chunk]
        table = Table([cells], colWidths=[(6.7 / max(1, len(cells))) * inch] * len(cells))
        table.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ]))
        rows.append([table])
    tag_bits = list(comp.get("reasons", [])) + list(comp.get("adjustment_flags", [])) + list(comp.get("sale_flags", []))
    if comp.get("basis"):
        tag_bits.insert(0, comp["basis"])
    if tag_bits:
        rows.append([Paragraph(xml_escape(" · ".join(tag_bits)), styles["tagline"])])
    for permit in comp.get("permits", []):
        label = xml_escape(permit.get("label") or "permit evidence")
        details = " · ".join(bit for bit in (
            f"{_format_number(permit['units'])} units" if permit.get("units") else "",
            f"issued {permit['issued']}" if permit.get("issued") else "",
        ) if bit)
        if permit.get("url"):
            link = f'<a href="{xml_escape(permit["url"], {chr(34): "&quot;"})}" color="{accent_hex}"><u>{label}</u></a>'
        else:
            link = label
        suffix = f" — {xml_escape(details)}" if details else ""
        rows.append([Paragraph(f"Permit: {link}{suffix}", styles["permit"])])
    if comp.get("source"):
        rows.append([Paragraph(xml_escape(f"Source: {comp['source']}"), styles["comp_meta"])])
    block = Table(rows, colWidths=[6.9 * inch])
    block.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.6, line),
        ("BACKGROUND", (0, 0), (0, 0), paper),
        ("LEFTPADDING", (0, 0), (-1, -1), 9),
        ("RIGHTPADDING", (0, 0), (-1, -1), 9),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    return [block, Spacer(1, 7)]


def suggest_subjects(*, q: str, limit: int = 8) -> dict[str, Any]:
    capped_limit = max(1, min(int(limit or 8), 20))
    if not _clean_text(q):
        return {"count": 0, "results": [], "source": {"mode": "sample", "note": "Enter an address or PID to search subjects."}}
    rows, mode = _query_subject_matches(q=q, limit=capped_limit)
    return {
        "count": len(rows),
        "results": rows,
        "source": {
            "mode": mode,
            "note": "Subject suggestions are read from property_intelligence when available.",
            "disclaimer": DISCLAIMER_TEXT,
        },
    }


def _load_property_records(
    *,
    subject: dict[str, Any],
    radius_km: float | None,
    limit: int,
    engine_mode: str = "resale",
    sale_window_months: int = 36,
) -> tuple[list[dict[str, Any]], str, dict[str, Any]]:
    if not db.database_ready():
        return _sample_records(), "sample", {}
    with db.connection() as con:
        if not _table_exists(con, "property_intelligence"):
            return _sample_records(), "sample", {}
        columns = _table_columns(con, "property_intelligence")
        resolved_subject = _resolve_subject(con, columns, subject)
        rows = _query_candidate_rows(
            con,
            columns,
            subject={**subject, **resolved_subject},
            radius_km=radius_km,
            limit=max(limit * 12, 100),
            engine_mode=engine_mode,
            sale_window_months=sale_window_months,
        )

    records = [_normalize_db_row(dict(row)) for row in rows]
    records = [record for record in records if record]
    if engine_mode == "development":
        records = _attach_development_unit_availability(records)
    subject_id = _clean_text(resolved_subject.get("id") or resolved_subject.get("pid"))
    subject_pid = _clean_text(resolved_subject.get("pid"))
    if subject_id:
        records = [record for record in records if _clean_text(record.get("id")) != subject_id
                   and (not subject_pid or _clean_text(record.get("pid")) != subject_pid)]
    return records, "postgres", resolved_subject


def _query_subject_matches(*, q: str, limit: int) -> tuple[list[dict[str, Any]], str]:
    if not db.database_ready():
        return [], "sample"
    with db.connection() as con:
        if not _table_exists(con, "property_intelligence"):
            return [], "sample"
        columns = _table_columns(con, "property_intelligence")
        rows = _query_candidate_rows(con, columns, subject={"location": q}, radius_km=None, limit=limit, subject_lookup=True)
    return [_subject_suggestion(_normalize_db_row(dict(row))) for row in rows], "postgres"


def _table_columns(con: Any, table_name: str) -> set[str]:
    rows = con.execute(
        "SELECT column_name AS name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = %s",
        (table_name,),
    ).fetchall()
    return {str(row["name"]) for row in rows}


def _resolve_subject(con: Any, columns: set[str], subject: dict[str, Any]) -> dict[str, Any]:
    location = _clean_text(subject.get("location"))
    if not location:
        return {"subject_mode": "market_area"}
    requested_mode = _clean_text(subject.get("subject_mode")).lower()
    if requested_mode in {"market_area", "hypothetical"}:
        return {"subject_mode": requested_mode}
    rows = _query_candidate_rows(con, columns, subject={"location": location}, radius_km=None, limit=5, subject_lookup=True)
    if not rows:
        return {"subject_mode": "market_area"}
    records = [_normalize_db_row(dict(row)) for row in rows]
    exact = [candidate for candidate in records if _is_exact_subject_match(location, candidate)]
    if len(exact) != 1:
        return {
            "subject_mode": "market_area",
            "resolution_warning": "Location did not identify one assessment account. Choose a specific account; ParcelSignal kept the user-supplied acreage, units, and property use.",
        }
    record = exact[0]
    return {
        "id": record.get("id"),
        "pid": record.get("pid"),
        "location": record.get("address") or subject.get("location"),
        "municipality": record.get("municipality") or subject.get("municipality"),
        "property_type": record.get("property_type") or subject.get("property_type"),
        "acres": record.get("acres") if record.get("acres") is not None else subject.get("acres"),
        "space_sqft": record.get("space_sqft") if record.get("space_sqft") is not None else subject.get("space_sqft"),
        "proposed_units": record.get("units") if record.get("units") is not None else subject.get("proposed_units"),
        "assessed_value": record.get("assessed_value"),
        "year_built": record.get("year_built"),
        "bedrooms": record.get("bedrooms"),
        "bathrooms": record.get("bathrooms"),
        "construction_grade": record.get("construction_grade"),
        "lat": record.get("lat"),
        "lon": record.get("lon"),
        "community": record.get("community"),
        "style": record.get("style"),
        "subject_mode": "selected_parcel",
    }


def _is_exact_subject_match(location: str, record: dict[str, Any]) -> bool:
    from .property_search import parse_identifier
    identifier = parse_identifier(location)
    if identifier and identifier[1]:
        kind, candidates = identifier
        fields = ('id',) if kind == 'aan' else ('pid',) if kind == 'pid' else ('id', 'pid')
        return any(_clean_text(record.get(field)) in candidates for field in fields)
    needle = _normalized_lookup_text(location)
    if not needle:
        return False
    return needle in {
        _normalized_lookup_text(record.get("pid")),
        _normalized_lookup_text(record.get("id")),
        _normalized_lookup_text(record.get("address")),
    }


def _query_candidate_rows(
    con: Any,
    columns: set[str],
    *,
    subject: dict[str, Any],
    radius_km: float | None,
    limit: int,
    subject_lookup: bool = False,
    engine_mode: str = "development",
    sale_window_months: int = 36,
) -> list[Any]:
    select_exprs = [_select_expr(columns, name, aliases) for name, aliases in _FIELD_ALIASES.items()]
    where_parts: list[str] = []
    params: list[Any] = []
    signal_parts: list[str] = []
    signal_params: list[Any] = []

    location = _clean_text(subject.get("location"))
    if location:
        if subject_lookup:
            from .property_search import parse_identifier, property_search_clause
            identifier = parse_identifier(location)
            if identifier and identifier[1]:
                clause, values = property_search_clause(location, columns)
                where_parts.append(clause)
                params.extend(values)
            else:
                like = f"%{location}%"
                text_exprs = [_coalesced_expr(columns, aliases) for aliases in (_FIELD_ALIASES["pid"], _FIELD_ALIASES["address"], _FIELD_ALIASES["id"])]
                where_parts.append("(" + " OR ".join(f"{expr} = %s OR {expr} ILIKE %s" for expr in text_exprs) + ")")
                for _ in text_exprs:
                    params.extend([location, like])
        elif len(location) >= 3:
            # Exclude the subject itself by an EXACT (case-insensitive) address
            # or PID match, not a substring: `NOT ILIKE '%88 Robie St%'` also
            # dropped "188 Robie St"/"288 Robie St", and a market-area location
            # like "Dartmouth" excluded every parcel whose address contains it.
            address_expr = _coalesced_expr(columns, _FIELD_ALIASES["address"])
            pid_expr = _coalesced_expr(columns, _FIELD_ALIASES["pid"])
            where_parts.append(
                f"(LOWER(TRIM({address_expr})) <> LOWER(TRIM(%s)) AND LOWER(TRIM({pid_expr})) <> LOWER(TRIM(%s)))"
            )
            params.extend([location, location])

    if not subject_lookup:
        municipality = _clean_text(subject.get("municipality"))
        if municipality:
            muni_like = f"%{municipality}%"
            muni_expr = _coalesced_expr(columns, _FIELD_ALIASES["municipality"])
            community_expr = _coalesced_expr(columns, _FIELD_ALIASES["community"])
            signal_parts.append(f"({muni_expr} ILIKE %s OR {community_expr} ILIKE %s)")
            signal_params.extend([muni_like, muni_like])

        class_token = _class_token(subject.get("property_type"))
        if class_token:
            class_expr = _coalesced_expr(columns, _FIELD_ALIASES["property_type"])
            class_terms = _class_search_terms(class_token)
            # Comparable searches should start with plausible property-use peers.
            # Keep this as an AND-level candidate gate; scoring still ranks exact vs related use later.
            where_parts.append("(" + " OR ".join(f"LOWER({class_expr}) LIKE %s" for _ in class_terms) + ")")
            params.extend([f"%{term}%" for term in class_terms])

        _add_numeric_band(signal_parts, signal_params, _numeric_expr(columns, _FIELD_ALIASES["units"]), _float_or_none(subject.get("proposed_units")), 0.55, 8)
        _add_numeric_band(signal_parts, signal_params, _numeric_expr(columns, _FIELD_ALIASES["acres"]), _float_or_none(subject.get("acres")), 0.65, 0.5)
        _add_numeric_band(signal_parts, signal_params, _numeric_expr(columns, _FIELD_ALIASES["space_sqft"]), _float_or_none(subject.get("space_sqft")), 0.75, 2500)

        lat = _float_or_none(subject.get("lat"))
        lon = _float_or_none(subject.get("lon"))
        if radius_km is not None and lat is not None and lon is not None and "lat" in columns and "lon" in columns:
            lat_delta = radius_km / 111.0
            lon_delta = radius_km / max(20.0, 111.0 * cos(radians(lat)))
            where_parts.append(f"({_pg_num('lat')} BETWEEN %s AND %s AND {_pg_num('lon')} BETWEEN %s AND %s)")
            params.extend([lat - lat_delta, lat + lat_delta, lon - lon_delta, lon + lon_delta])

        if signal_parts:
            where_parts.append("(" + " OR ".join(signal_parts) + ")")
            params.extend(signal_params)

    order_params: list[Any] = []
    if not subject_lookup and engine_mode == "resale":
        # Resale evidence gate: a validity-clean sale inside the window is a
        # candidate requirement, and the pool is pulled most-recent-sale first
        # (then nearest when the subject has coordinates) so the most relevant
        # sales enter the scored pool instead of the most-permitted parcels.
        effective = _parse_date(subject.get("effective_date")) or date.today()
        cutoff = (effective - timedelta(days=round(sale_window_months * 30.44))).isoformat()
        sale_date_expr = _coalesced_expr(columns, _FIELD_ALIASES["latest_sale_date"])
        sale_price_expr = _numeric_expr(columns, _FIELD_ALIASES["latest_sale_price"])
        where_parts.append(f"(COALESCE({sale_date_expr}, '') >= %s AND COALESCE({sale_price_expr}, 0) >= %s)")
        params.extend([cutoff, float(MIN_RESALE_PRICE)])
        where_parts.append(f"{sale_date_expr} <= %s")
        params.append(effective.isoformat())
        if "latest_sale_validity" in columns:
            where_parts.append("COALESCE(latest_sale_validity, '') = ''")
        order_expr = f"COALESCE({sale_date_expr}, '') DESC"
        lat = _float_or_none(subject.get("lat"))
        lon = _float_or_none(subject.get("lon"))
        if lat is not None and lon is not None and "lat" in columns and "lon" in columns:
            order_expr += (
                f", (({_pg_num('lat')} - %s) * ({_pg_num('lat')} - %s)"
                f" + ({_pg_num('lon')} - %s) * ({_pg_num('lon')} - %s)) ASC"
            )
            order_params.extend([lat, lat, lon, lon])
    else:
        order_expr = _candidate_order_expr(columns)

    cte = ""
    table = "property_intelligence"
    leading_params = []
    effective = _parse_date(subject.get("effective_date"))
    if not subject_lookup and engine_mode == "resale" and effective and effective < date.today() and "aan" in columns and _table_exists(con, "property_sales"):
        replacements = {"latest_sale_date":"sale_date", "latest_sale_price":"sale_price", "latest_sale_validity":"validity_flags"}
        fields = [f"h.{replacements[col]} AS {col}" if col in replacements else f"p.{col}" for col in sorted(columns)]
        cte = f"WITH candidate_properties AS (SELECT {', '.join(fields)} FROM property_intelligence p JOIN LATERAL (SELECT sale_date, sale_price, validity_flags FROM property_sales WHERE aan=p.aan AND sale_date <= %s ORDER BY sale_date DESC LIMIT 1) h ON true)"
        table = "candidate_properties"
        leading_params = [effective.isoformat()]
    where = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
    sql = f"""
        {cte}
        SELECT {", ".join(select_exprs)}
        FROM {table}
        {where}
        ORDER BY {order_expr}
        LIMIT %s
    """
    return con.execute(sql, [*leading_params, *params, *order_params, max(1, min(limit, 1000))]).fetchall()


def _normalize_db_row(row: dict[str, Any]) -> dict[str, Any]:
    attrs: dict[str, Any] = {}
    raw_attrs = row.get("attributes_json")
    if raw_attrs:
        try:
            parsed = json.loads(str(raw_attrs))
            if isinstance(parsed, dict):
                attrs.update(parsed)
        except json.JSONDecodeError:
            pass
    attrs.update({key: value for key, value in row.items() if key != "attributes_json" and value not in (None, "")})
    source_fields = [key for key, value in attrs.items() if value not in (None, "")][:24]
    return {
        "id": _first(attrs, "id", "record_key", "aan", "parcel_id", "pid") or "unknown",
        "dwelling_count": _int_or_none(attrs.get("dwelling_count")),
        "address": _first(attrs, "address", "civic_address", "Civic_Address", "Address") or "",
        "pid": _first(attrs, "pid", "PID", "parcel_id") or "",
        "municipality": _first(attrs, "municipality", "municipal_unit", "Municipality") or "",
        "community": _first(attrs, "community", "Community", "county") or "",
        "property_type": _first(attrs, "property_type", "inferred_property_class", "Property_Type", "type", "class") or "Unknown",
        "acres": _float_or_none(_first(attrs, "acres", "land_acres", "lot_acres", "lot", "land_area_acres")),
        "space_sqft": _float_or_none(_first(attrs, "space_sqft", "residential_sqft", "commercial_total_sqft", "bld_area", "building_area_sqft", "floor_area_sqft")),
        "units": _int_or_none(_first(attrs, "units", "proposed_units", "residential_living_units", "commercial_living_units", "total_end_units")),
        "assessed_value": _int_or_none(_first(attrs, "assessed_value", "assessment_value", "assessed")),
        "permit_count": _int_or_none(_first(attrs, "permit_count", "hrm_permit_count", "cbrm_permit_count")),
        "permit_value_sum": _int_or_none(_first(attrs, "permit_value_sum", "permit_value", "construction_value")),
        "latest_permit_date": _first(attrs, "latest_permit_date", "permit_date", "issued_date"),
        "latest_sale_date": _first(attrs, "latest_sale_date", "sale_date"),
        "latest_sale_price": _int_or_none(_first(attrs, "latest_sale_price", "sale_price")),
        "latest_sale_validity": _first(attrs, "latest_sale_validity"),
        "sales_count": _int_or_none(_first(attrs, "sales_count")),
        "max_sale_price": _int_or_none(_first(attrs, "max_sale_price")),
        "year_built": _int_or_none(_first(attrs, "year_built", "residential_year_built", "commercial_year_built")),
        "bedrooms": _int_or_none(_first(attrs, "bedrooms")),
        "bathrooms": _float_or_none(_first(attrs, "bathrooms")),
        "construction_grade": _clean_text(_first(attrs, "construction_grade", "grade")) or None,
        "style": _clean_text(_first(attrs, "style", "residential_style")) or None,
        "garage": _clean_text(_first(attrs, "garage")) or None,
        "lat": _float_or_none(_first(attrs, "lat", "latitude")),
        "lon": _float_or_none(_first(attrs, "lon", "lng", "longitude")),
        "permit_signal": _permit_signal(attrs),
        "zoning": _first(attrs, "zoning", "zoning_code", "Zoning", "ZONE"),
        "zoning_name": _first(attrs, "zoning_name"),
        "source": _first(attrs, "enrichment_sources", "source", "source_id") or "property_intelligence",
        "source_fields": source_fields,
        "raw_attributes": attrs,
    }


def _attach_development_unit_availability(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    pids = {_normalize_pid(record.get("pid")) for record in records if _normalize_pid(record.get("pid"))}
    if not pids or not db.database_ready():
        return records
    with db.connection() as con:
        if not _table_exists(con, "cross_source_records"):
            return records
        permit_rows = _development_permit_rows_by_pid(con, pids)
    if not permit_rows:
        return records
    enriched = []
    for record in records:
        pid = _normalize_pid(record.get("pid"))
        permits = permit_rows.get(pid, [])
        if not permits:
            enriched.append(record)
            continue
        units = max((_int_or_none(item.get("units")) or 0) for item in permits)
        out = dict(record)
        out["development_unit_availability"] = {
            "status": "permit-derived" if units else "permit-linked-units-unavailable",
            "units": units or None,
            "evidence_count": len(permits),
            "permits": permits[:8],
        }
        price = _float_or_none(out.get("latest_sale_price"))
        # Current permit units cannot establish units in the historic asset.
        out["implied_per_door"] = None
        enriched.append(out)
    return enriched


def _development_permit_rows_by_pid(con: Any, pids: set[str]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    dataset_to_layer = {
        dataset_id: layer
        for layer in ("building", "construction", "engineering", "landuse")
        for dataset_id in HRM_EVIDENCE_DATASETS[layer]
    }
    dataset_ids = tuple(dataset_to_layer)
    placeholders = ",".join("%s" for _ in dataset_ids)
    pid_placeholders = ",".join("%s" for _ in pids)
    # Guarded PID cast: dirty/non-numeric PID text yields NULL (excluded) instead
    # of aborting the statement, so the tolerant primary query always runs.
    pid_expr = (
        "to_char(NULLIF(regexp_replace((attributes_json::jsonb ->> 'PID'), '[^0-9]', '', 'g'), '')::bigint, 'FM00000000')"
    )
    rows = con.execute(
        f"""
        SELECT dataset_id, attributes_json
        FROM cross_source_records
        WHERE dataset_id IN ({placeholders})
          AND {pid_expr} IN ({pid_placeholders})
        """,
        [*dataset_ids, *sorted(pids)],
    ).fetchall()
    for db_row in rows:
        try:
            attrs = json.loads(db_row["attributes_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(attrs, dict):
            continue
        layer = dataset_to_layer.get(str(db_row["dataset_id"]))
        if not layer:
            continue
        row = _canonicalize_hrm_record(attrs, str(db_row["dataset_id"]))
        pid = _normalize_pid(row.get("PID"))
        if pid not in pids:
            continue
        units = _permit_available_units(row)
        if not units and not _is_development_permit(row):
            continue
        out.setdefault(pid, []).append(_development_permit_summary(row, layer, units))
    for rows_for_pid in out.values():
        rows_for_pid.sort(key=lambda item: (item.get("units") or 0, item.get("issued") or ""), reverse=True)
    return out


def _permit_available_units(row: dict[str, Any]) -> int | None:
    unit_fields = (
        "TOTAL_END_RESIDENTIAL_UNITS",
        "NET_NEW_UNITS",
        "NEW_RES_UNITS",
        "SUBPRESUNIT",
        "total_end_units",
        "proposed_units",
    )
    values = [_int_or_none(row.get(field)) or 0 for field in unit_fields]
    description = _clean_text(row.get("WORK_DESCRIPTION"))
    for match in re.finditer(r"\b(\d{1,5})\s*(?:unit|units|dwelling|dwellings|apartment|apartments)\b", description, re.I):
        values.append(int(match.group(1)))
    units = max(values or [0])
    return units or None


def _is_development_permit(row: dict[str, Any]) -> bool:
    text = " ".join(_clean_text(row.get(k)) for k in ("WORK_TYPE", "WORK_DESCRIPTION", "TYPE_OF_STRUCTURE", "PRIMARY_WORK_SCOPE"))
    return bool(MULTI_UNIT_RE.search(text) or COMMERCIAL_RE.search(text) or _clean_text(row.get("WORK_TYPE")).lower() in QUALIFYING_NEW_BUILD_WORK_TYPES)


def _development_permit_summary(row: dict[str, Any], layer: str, units: int | None) -> dict[str, Any]:
    permit_number = _clean_text(row.get("PERMIT_NUMBER"))
    return {
        "permit_number": permit_number or None,
        "dataset_id": row.get("_dataset_id"),
        "layer": layer,
        "issued": str(_permit_date(row)) if _permit_date(row) else None,
        "work_type": row.get("WORK_TYPE"),
        "work_description": row.get("WORK_DESCRIPTION"),
        "units": units,
        "estimated_value": _int_or_none(row.get("ESTIMATED_PROJECT_VALUE")),
        "open_data_url": _permit_open_data_url(layer, permit_number),
    }


def _permit_open_data_url(layer: str, permit_number: str) -> str:
    base = HRM_EVIDENCE_LAYER_URLS.get(layer, HRM_EVIDENCE_LAYER_URLS["building"])
    if not permit_number:
        return base
    where = quote(f"PERMIT_NUMBER='{permit_number}'", safe="")
    return f"{base}?where={where}&outFields=*&f=json"


def _record_available_units(record: dict[str, Any]) -> int | None:
    direct = _int_or_none(record.get("units"))
    if direct:
        return direct
    availability = record.get("development_unit_availability")
    if isinstance(availability, dict):
        return _int_or_none(availability.get("units"))
    return None


def _credible_comparable_class(record: dict[str, Any], subject: dict[str, Any]) -> bool:
    """Reject appraisal-nonsense candidates before scoring.

    A residential subject should not return pure commercial/office/retail/land records just
    because they are nearby or have permit activity. Mixed-use can be a secondary peer only
    when the subject is mixed-use or the record has real residential unit evidence.
    """
    subject_token = _class_token(subject.get("property_type"))
    record_token = _class_token(record.get("property_type"))
    if not subject_token or subject_token == "unknown" or not record_token or record_token == "unknown":
        return True
    if subject_token == record_token:
        return True
    if subject_token in {"residential", "multi-family", "single-family"}:
        return record_token in {"residential", "multi-family", "single-family"} or (
            record_token == "mixed-use" and (_record_available_units(record) or 0) > 0
        )
    if subject_token == "mixed-use":
        return record_token in {"mixed-use", "commercial", "residential", "multi-family"}
    if subject_token == "commercial":
        return record_token in {"commercial", "mixed-use"}
    if subject_token == "land":
        return record_token == "land"
    return _related_class(record.get("property_type"), subject.get("property_type"))


def _score_resale(record: dict[str, Any], subject: dict[str, Any]) -> dict[str, Any]:
    components = {}; differences = {}; missing = []; reasons = []; adjustments = []
    weights = {}; available = 0
    def factor(name, weight, value, target, similarity):
        nonlocal available
        if target in (None, "", 0): return
        weights[name] = weight
        if value in (None, "", 0):
            missing.append(name); components[name] = 0; return
        available += weight
        components[name] = round(weight * similarity(value, target), 3)
    factor("property_class", 15, record.get("property_type"), subject.get("property_type"), lambda x,y: 1 if _same_class(x,y) else .4)
    factor("municipality", 10, record.get("municipality"), subject.get("municipality"), lambda x,y: 1 if _same_text(x,y) else .3 if _contains_text(x,y) else 0)
    factor("submarket", 8, record.get("community"), subject.get("community"), lambda x,y: 1 if _same_text(x,y) else 0)
    for name,target_name,weight,tolerance in [("space_sqft","space_sqft",22,1),("acres","acres",14,1),("year_built","year_built",12,60),("units","proposed_units",6,1),("bedrooms","bedrooms",4,4),("bathrooms","bathrooms",4,3)]:
        value=_float_or_none(record.get(name))
        if name=="units" and (record.get("dwelling_count") or 0)>1: value=None
        target=_float_or_none(subject.get(target_name))
        if value and target:
            delta=value-target; pct=100*delta/target
            differences[name]={"subject":target,"candidate":value,"absolute":round(delta,2),"percent":round(pct,1)}
            mismatch=abs(delta)/tolerance if name in ("year_built","bedrooms","bathrooms") else abs(delta)/target
            factor(name,weight,value,target,lambda x,y: max(0,1-mismatch))
            if name=="year_built":
                if abs(delta)<=10:reasons.append("year built within 10 years")
                else:adjustments.append(f"Year built differs by {int(abs(delta))} years")
            elif abs(pct)>25:adjustments.append(f"{name.replace('_',' ')} differs by {pct:+.0f}%")
        else: factor(name,weight,value,target,lambda x,y:0)
    factor("grade",4,record.get("construction_grade"),subject.get("construction_grade"),lambda x,y:1 if _same_text(x,y) else 0)
    factor("style",4,record.get("style"),subject.get("style"),lambda x,y:1 if _same_text(x,y) else 0)
    distance=None
    if all(item.get(k) is not None for item in (record,subject) for k in ("lat","lon")):
        distance=_distance_km(float(subject["lat"]),float(subject["lon"]),float(record["lat"]),float(record["lon"]))
        weights["distance"]=7;available+=7;components["distance"]=7*max(0,1-distance/15)
    sale=_parse_date(record.get("latest_sale_date"));effective=_parse_date(subject.get("effective_date")) or date.today()
    recency=_months_since(sale,effective) if sale else None
    weights["recency"]=7;components["recency"]=7*max(0,1-(recency or 0)/120) if recency is not None and sale<=effective else 0
    if sale:
        available+=7
        if recency is not None and recency<=12: reasons.append("sale within 12 months")
    total=sum(weights.values()) or 1;score=round(100*sum(components.values())/total)
    flags=list(record.get("latest_sale_validity") or []) if isinstance(record.get("latest_sale_validity"),list) else [x for x in str(record.get("latest_sale_validity") or '').split(',') if x]
    year=_int_or_none(record.get("year_built"))
    if sale and year and sale.year<year:
        flags.append("sale_predates_current_improvements");adjustments.append("Sale predates current improvements; historic characteristics unknown")
    coverage=round(100*available/total)
    quality="Published sale; registry / condition unverified" if sale and record.get("latest_sale_price") else "Sale evidence unavailable"
    if flags:quality="Sale requires qualification: "+', '.join(flags)
    if (record.get("dwelling_count") or 0)>1: adjustments.append("Multiple dwelling observations; verify building identities and total units")
    if missing:adjustments.append("Missing candidate attributes: "+', '.join(missing))
    if _same_class(record.get("property_type"),subject.get("property_type")):reasons.append("same property class")
    if _class_token(subject.get("property_type"))=="land": adjustments.append("requires zoning/entitlement verification")
    label="land sale candidate" if _class_token(subject.get("property_type"))=="land" else "strong peer" if score>=85 and not adjustments and coverage>=90 else "usable with adjustments" if score>=60 else "review differences"
    return dict(record,score=score,confidence_rank=3 if label=="strong peer" else 2,match_quality=label,reasons=reasons or ["Review physical differences"],score_components=components,differences=differences,missing_attributes=missing,evidence_quality=quality,attribute_coverage_pct=coverage,adjustment_flags=adjustments,distance_km=round(distance,2) if distance is not None else None,sale_recency_months=recency,latest_sale_validity=flags,implied_per_door=None)


def _score_record(record: dict[str, Any], subject: dict[str, Any], *, engine_mode: str = "development") -> dict[str, Any]:
    if engine_mode == "resale":
        return _score_resale(record, subject)
    score = 15.0
    reasons: list[str] = []
    adjustments: list[str] = []
    components: dict[str, float] = {}

    if _same_text(record.get("municipality"), subject.get("municipality")):
        score += 24
        components["location"] = 24
        reasons.append("same municipality")
    elif _contains_text(record.get("municipality"), subject.get("municipality")):
        score += 12
        components["location"] = 12
        reasons.append("related municipality text")

    if _same_class(record.get("property_type"), subject.get("property_type")):
        score += 28
        components["property_class"] = 28
        reasons.append("same property class")
    elif _related_class(record.get("property_type"), subject.get("property_type")):
        score += 12
        components["property_class"] = 12
        reasons.append("related property class")
        adjustments.append("secondary property-use match")

    units_score = _scale_score(_float_or_none(_record_available_units(record)), _float_or_none(subject.get("proposed_units")), 22)
    components["unit_scale"] = round(units_score, 2)
    score += units_score
    if units_score >= 16:
        reasons.append("similar unit scale")
    elif units_score > 0:
        reasons.append("partial unit-scale match")
        adjustments.append("unit scale adjustment likely")

    acres_score = _scale_score(_float_or_none(record.get("acres")), _float_or_none(subject.get("acres")), 14)
    components["parcel_size"] = round(acres_score, 2)
    score += acres_score
    if acres_score >= 10:
        reasons.append("similar parcel size")
    elif acres_score > 0:
        adjustments.append("parcel size adjustment likely")

    space_score = _scale_score(_float_or_none(record.get("space_sqft")), _float_or_none(subject.get("space_sqft")), 10)
    components["building_area"] = round(space_score, 2)
    score += space_score
    if space_score >= 7:
        reasons.append("similar building area")
    elif space_score > 0:
        adjustments.append("building area adjustment likely")

    if record.get("permit_signal"):
        score += 3
        reasons.append("permit/development signal")

    year_score = 8 * max(0, 1 - abs(float(record["year_built"]) - float(subject["year_built"])) / 60) if record.get("year_built") and subject.get("year_built") else 0
    if year_score:
        components["age"] = round(year_score, 2)
        score += year_score
        if year_score >= 6:
            reasons.append("similar age")
        else:
            adjustments.append("age/condition adjustment likely")

    beds_score = _scale_score(_float_or_none(record.get("bedrooms")), _float_or_none(subject.get("bedrooms")), 4)
    baths_score = _scale_score(_float_or_none(record.get("bathrooms")), _float_or_none(subject.get("bathrooms")), 3)
    if beds_score or baths_score:
        components["bed_bath"] = round(beds_score + baths_score, 2)
        score += beds_score + baths_score
        if beds_score + baths_score >= 5:
            reasons.append("similar bed/bath count")

    if _same_text(record.get("construction_grade"), subject.get("construction_grade")):
        components["grade"] = 3
        score += 3
        reasons.append("same construction grade")
    elif _clean_text(record.get("construction_grade")) and _clean_text(subject.get("construction_grade")):
        adjustments.append("quality/grade adjustment likely")

    assessment_score = _scale_score(_float_or_none(record.get("assessed_value")), _float_or_none(subject.get("assessed_value")), 10)
    components["assessment"] = round(assessment_score, 2)
    score += assessment_score
    if assessment_score >= 7:
        reasons.append("similar assessment")
    elif assessment_score > 0:
        adjustments.append("assessment adjustment likely")

    permit_value_score = min(5.0, (_float_or_none(record.get("permit_value_sum")) or 0) / 250000)
    if permit_value_score:
        score += permit_value_score
        reasons.append("permit value signal")

    if _recent_year(record.get("latest_permit_date")):
        score += 4
        reasons.append("recent permit activity")

    sale_date = _parse_date(record.get("latest_sale_date"))
    sale_recency_months = _months_since(sale_date) if sale_date else None
    if engine_mode == "resale":
        # Recency is a first-class comparability factor in resale mode — a
        # dated sale needs a market-conditions adjustment, not equal footing.
        if record.get("latest_sale_price") and sale_recency_months is not None:
            if sale_recency_months <= 12:
                components["sale_recency"] = 10
                score += 10
                reasons.append("sale within 12 months")
            elif sale_recency_months <= 24:
                components["sale_recency"] = 6
                score += 6
                reasons.append("sale within 24 months")
            elif sale_recency_months <= 36:
                components["sale_recency"] = 3
                score += 3
                reasons.append("sale within 36 months")
            else:
                adjustments.append("dated sale — market-conditions adjustment required")
    elif record.get("latest_sale_price") and record.get("latest_sale_date"):
        score += 2
        reasons.append("sale evidence available")

    distance = None
    if subject.get("lat") is not None and subject.get("lon") is not None and record.get("lat") is not None and record.get("lon") is not None:
        distance = _distance_km(float(subject["lat"]), float(subject["lon"]), float(record["lat"]), float(record["lon"]))
        if distance <= 1:
            score += 12
            components["proximity"] = 12
            reasons.append("within 1 km")
        elif distance <= 5:
            score += 8
            components["proximity"] = 8
            reasons.append("within 5 km")
        elif distance <= 15:
            score += 4
            components["proximity"] = 4
            reasons.append("within 15 km")
        else:
            adjustments.append("outside immediate market area")

    if _class_token(subject.get("property_type")) == "land" and _float_or_none(subject.get("proposed_units")):
        if not _is_development_reference(record):
            adjustments.append("requires zoning/entitlement verification")
            adjustments.append("land sale candidate, not confirmed density precedent")
        elif _float_or_none(_record_available_units(record)) and _float_or_none(subject.get("proposed_units")):
            record_density = _density_units_per_acre(record)
            subject_density = _density_units_per_acre(subject)
            if record_density and subject_density:
                components["density"] = round(_scale_score(record_density, subject_density, 8), 2)
                if components["density"] >= 5:
                    reasons.append("similar development density")
                else:
                    adjustments.append("density scale adjustment likely")

    final_score = max(0, min(100, round(score)))
    quality, confidence_rank = _match_quality(final_score, reasons, adjustments, record=record, subject=subject)
    result = dict(record)
    result["score"] = final_score
    result["confidence_rank"] = confidence_rank
    result["match_quality"] = quality
    result["score_components"] = components
    result["adjustment_flags"] = adjustments[:6]
    result["reasons"] = reasons or ["limited comparable signal"]
    result["distance_km"] = round(distance, 2) if distance is not None else None
    result["sale_recency_months"] = sale_recency_months
    return result


def _match_quality(score: int, reasons: list[str], adjustments: list[str], *, record: dict[str, Any] | None = None, subject: dict[str, Any] | None = None) -> tuple[str, int]:
    record = record or {}
    subject = subject or {}
    label = _infer_evidence_label(record, subject)
    if label:
        if label == "density precedent":
            return label, 4
        if label == "development activity reference":
            return label, 3
        return label, 2
    if score >= 82 and "same property class" in reasons and not any("secondary" in item for item in adjustments):
        return "strong peer", 3
    if score >= 68:
        return "usable with adjustments", 2
    return "weak / review manually", 1


def _infer_evidence_label(record: dict[str, Any], subject: dict[str, Any]) -> str:
    subject_token = _class_token(subject.get("property_type"))
    record_token = _class_token(record.get("property_type"))
    if subject_token == "land" and _float_or_none(subject.get("proposed_units")):
        if _is_density_precedent(record):
            return "density precedent"
        if _is_development_reference(record):
            return "development activity reference"
        if record_token == "land":
            return "land sale candidate"
        return "assessment context only"
    return ""


def _is_density_precedent(record: dict[str, Any]) -> bool:
    return bool((_record_available_units(record) or 0) >= 10 and _float_or_none(record.get("acres")))


def _is_development_reference(record: dict[str, Any]) -> bool:
    text = " ".join(
        _clean_text(record.get(key)).lower()
        for key in ("permit_signal", "permit_description", "source", "property_type")
    )
    return _is_density_precedent(record) or "development" in text or "permit" in text or (_float_or_none(record.get("permit_value_sum")) or 0) >= 1_000_000


def _density_units_per_acre(item: dict[str, Any]) -> float | None:
    units = _float_or_none(_record_available_units(item) or item.get("proposed_units"))
    acres = _float_or_none(item.get("acres"))
    if units is None or not acres or acres <= 0:
        return None
    return units / acres


def _scale_score(value: float | None, target: float | None, max_points: int) -> float:
    if value is None or target is None or target <= 0:
        return 0.0
    ratio = abs(value - target) / max(target, value, 1)
    return max(0.0, max_points * (1 - min(ratio, 1)))


def _permit_signal(attrs: dict[str, Any]) -> str:
    explicit = _first(attrs, "permit_signal", "description", "Work_Description")
    if explicit:
        return str(explicit)
    count = _int_or_none(_first(attrs, "permit_count", "hrm_permit_count", "cbrm_permit_count"))
    value = _int_or_none(_first(attrs, "permit_value_sum"))
    latest = _first(attrs, "latest_permit_date")
    parts: list[str] = []
    if count:
        parts.append(f"{count} permit signal{'s' if count != 1 else ''}")
    if value:
        parts.append(f"${value:,} permit value")
    if latest:
        parts.append(f"latest {latest}")
    return "; ".join(parts)

ARCGIS_BASE = "https://services2.arcgis.com/11XBiaBYA9Ep0yNJ/arcgis/rest/services"
HRM_EVIDENCE_LAYER_URLS = {
    "building": f"{ARCGIS_BASE}/PPLC_Permits_Geolocated/FeatureServer/0/query",
    "construction": f"{ARCGIS_BASE}/PPLC_Permits_Geolocated/FeatureServer/1/query",
    "engineering": f"{ARCGIS_BASE}/PPLC_Permits_Geolocated/FeatureServer/2/query",
    "landuse": f"{ARCGIS_BASE}/PPLC_Permits_Geolocated/FeatureServer/4/query",
    "subdivision": f"{ARCGIS_BASE}/PPLC_Subdivision_Applications_Geolocated/FeatureServer/0/query",
}
HRM_EVIDENCE_DATASETS = {
    "building": ("hrm_issued_building_permits", "hrm_building_permit"),
    "construction": ("hrm_issued_construction_permits",),
    "engineering": ("hrm_issued_engineering_permits",),
    "landuse": ("hrm_issued_landuse_permits",),
    "subdivision": ("hrm_subdivision_apps_geolocated",),
}
SUBURBAN_EXCLUDE_DEFAULT = {
    "HAMMONDS PLAINS", "UPPER SACKVILLE", "FALL RIVER", "WINDSOR JUNCTION",
    "WAVERLEY", "BEAVER BANK", "MIDDLE SACKVILLE", "LOWER SACKVILLE",
}
QUALIFYING_NEW_BUILD_WORK_TYPES = {"new building", "demolition + new building"}
DEMOLITION_WORK_TYPES = {"demolition", "demolition + new building"}
DEV_UNIT_FLOOR = 4
MIN_SALE_PRICE = 50_000
MIN_RESALE_PRICE = 10_000
MULTI_UNIT_RE = re.compile(r"(apartment|multi[- ]unit|mixed[- ]use|townhouse|mid[- ]rise|condominium|\b\d+[- ]unit\b|dwellings)", re.I)
RES_DEV_EXCLUDE_RE = re.compile(r"(accessory structure|short term rental|secondary suite|single detached)", re.I)
COMMERCIAL_RE = re.compile(r"(retail|storefront|\bstore\b|shop|plaza|restaurant|office|commercial|industrial|warehouse|self[- ]storage|auto|gas station|service station|convenience|medical|clinic|hotel|motel|manufacturing|fabrication|business park|drive[- ]thru|drive[- ]through|pharmacy|bank|salon|fitness|gym|contractor)", re.I)
COMMERCIAL_REJECT_RE = re.compile(r"(accessory structure|temporary|mobile|tent|institutional|school|church|renovation|sign|tenant fit[- ]up|change of use|single[- ]detached|secondary suite)", re.I)


def _apply_hrm_evidence_screen(
    *,
    subject: dict[str, Any],
    candidates: list[dict[str, Any]],
    property_type: str,
    radius_km: float | None,
    suburban_exclude_communities: list[str] | None = None,
) -> dict[str, Any]:
    """Second-stage HRM buyer-behaviour screen ported from beta/*_comps_v2.py.

    Applies only to real PVSC sale candidates (PID + sale date + sale price) when the
    HRM ArcGIS harvest is available. Fixture/demo rows without sale evidence keep
    the legacy score-only path so demos and older tests do not masquerade as rejected sales.
    """
    sale_candidates = [row for row in candidates if _normalize_pid(row.get("pid")) and _parse_date(row.get("latest_sale_date")) and (_float_or_none(row.get("latest_sale_price")) or 0) >= MIN_SALE_PRICE]
    if not sale_candidates:
        return {"applied": False, "reason": "candidate pool has no PVSC sale-date/price rows to screen"}
    if not db.database_ready():
        return {"applied": False, "reason": "Comparable evidence is temporarily unavailable"}

    with db.connection() as con:
        if not _table_exists(con, "cross_source_records"):
            return {"applied": False, "reason": "cross_source_records evidence table is unavailable"}
        pid_set = {_normalize_pid(row.get("pid")) for row in sale_candidates}
        subdivisions = _load_hrm_subdivisions(con)
        subdiv_by_pid = _index_subdivisions_by_pid(subdivisions)
        successors_by_pid = _expand_successor_pids(pid_set, subdiv_by_pid)
        related_pids = set(pid_set)
        for kids in successors_by_pid.values():
            related_pids.update(kids)
        permit_rows = _load_hrm_permit_evidence(con, related_pids)

    out_dir = _evidence_output_dir()
    primary_rows: list[dict[str, Any]] = []
    rejected_rows: list[dict[str, Any]] = []
    evidence_docs: list[dict[str, Any]] = []
    survivors: list[dict[str, Any]] = []
    mode = "commercial" if _class_token(property_type) in {"commercial", "mixed-use"} else "residential"
    suburban_exclude = { _clean_text(item).upper() for item in (suburban_exclude_communities or []) if _clean_text(item) } or SUBURBAN_EXCLUDE_DEFAULT
    for row in sale_candidates:
        ok, basis, dossier, reason = _evaluate_hrm_candidate(row, permits_by_pid=permit_rows, subdiv_by_pid=subdiv_by_pid, successors_by_pid=successors_by_pid, mode=mode, suburban_exclude=suburban_exclude)
        if ok:
            enriched = dict(row)
            enriched.update({
                "qualification_basis": ",".join(basis),
                "evidence_strength": dossier.get("evidence_strength"),
                "denominator_units": dossier.get("denominator_units"),
                "implied_per_door": dossier.get("implied_per_door"),
                "evidence": dossier,
            })
            survivors.append(enriched)
            primary_rows.append(_primary_export_row(enriched, dossier))
            evidence_docs.append(dossier)
        else:
            rejected_rows.append(_rejected_export_row(row, basis, reason))

    files = _write_evidence_exports(out_dir, primary_rows, rejected_rows, evidence_docs, subject=subject, radius_km=radius_km)
    return {
        "applied": True,
        "mode": mode,
        "candidate_count": len(sale_candidates),
        "survivor_count": len(survivors),
        "rejected_count": len(rejected_rows),
        "files": files,
        "survivors": survivors,
    }


def _load_cross_source_dataset(con: Any, dataset_ids: tuple[str, ...]) -> list[dict[str, Any]]:
    placeholders = ",".join("%s" for _ in dataset_ids)
    rows = con.execute(f"SELECT dataset_id, attributes_json FROM cross_source_records WHERE dataset_id IN ({placeholders})", list(dataset_ids)).fetchall()
    out = []
    for row in rows:
        try:
            attrs = json.loads(row["attributes_json"])
            if isinstance(attrs, dict):
                out.append(_canonicalize_hrm_record(attrs, str(row["dataset_id"])))
        except (TypeError, json.JSONDecodeError):
            continue
    return out


def _load_hrm_subdivisions(con: Any) -> list[dict[str, Any]]:
    return _load_cross_source_dataset(con, HRM_EVIDENCE_DATASETS["subdivision"])


def _load_hrm_permit_evidence(con: Any, pids: set[str]) -> dict[str, dict[str, list[dict[str, Any]]]]:
    indexed = {layer: {} for layer in ("building", "construction", "engineering", "landuse")}
    for layer in indexed:
        for row in _load_cross_source_dataset(con, HRM_EVIDENCE_DATASETS[layer]):
            pid = _normalize_pid(row.get("PID"))
            if pid in pids:
                indexed[layer].setdefault(pid, []).append(row)
    return indexed


def _canonicalize_hrm_record(attrs: dict[str, Any], dataset_id: str) -> dict[str, Any]:
    out = dict(attrs)
    aliases = {
        "PERMIT_NUMBER": ("PERMIT_NUMBER", "Permit_Number", "APNO"),
        "DATE_OF_PERMIT_ISSUANCE": ("DATE_OF_PERMIT_ISSUANCE", "Date_of_Permit_Issuance", "ISSDTTM"),
        "DATE_OF_SUBMISSION": ("DATE_OF_SUBMISSION", "Date_of_Submission", "APDTTM", "SUBMITDATE"),
        "WORK_TYPE": ("WORK_TYPE", "Work_Type", "PERMIT_TYPE"),
        "PRIMARY_WORK_SCOPE": ("PRIMARY_WORK_SCOPE", "Primary_Work_Scope"),
        "WORK_DESCRIPTION": ("WORK_DESCRIPTION", "Work_Description", "DESCRIPT", "SHORT_PROJECT_DESCRIPTION", "LONG_PROJECT_DESCRIPTION", "DESCRIPACT"),
        "TYPE_OF_STRUCTURE": ("TYPE_OF_STRUCTURE", "Type_of_Structure", "ALTERNATE_BUILDING_TYPE"),
        "TOTAL_END_RESIDENTIAL_UNITS": ("TOTAL_END_RESIDENTIAL_UNITS", "Total_End_Residential_Units", "NEW_RES_UNITS"),
        "NET_NEW_UNITS": ("NET_NEW_UNITS", "Net_New_Units", "NEW_RES_UNITS"),
        "EXISTING_RESIDENTIAL_UNITS": ("EXISTING_RESIDENTIAL_UNITS", "Existing_Residential_Units", "EXIST_RES_UNITS"),
        "ESTIMATED_PROJECT_VALUE": ("ESTIMATED_PROJECT_VALUE", "Estimated_Project_Value", "ESTIMATED_VALUE_OF_PROJECT", "DECLVLTN"),
        "CIVIC_NUMBER": ("CIVIC_NUMBER", "Civic_Number", "STNO"),
        "STREET_NAME": ("STREET_NAME", "Street_Name", "STNAME"),
        "COMMUNITY": ("COMMUNITY", "Community", "CITY", "GSA_NAME", "SUBCOMNAME"),
        "PID": ("PID",),
        "SUBPRESUNIT": ("SUBPRESUNIT",),
        "APP_NUM": ("APP_NUM",),
    }
    for target, keys in aliases.items():
        value = _first(attrs, *keys)
        if value not in (None, ""):
            out[target] = value
    out["_dataset_id"] = dataset_id
    return out


def _index_subdivisions_by_pid(apps: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for app in apps:
        for pid in _parse_subdiv_pid_list(app.get("PID")):
            out.setdefault(pid, []).append(app)
    return out


def _expand_successor_pids(subject_pids: set[str], subdiv_by_pid: dict[str, list[dict[str, Any]]]) -> dict[str, list[str]]:
    out = {}
    for pid in subject_pids:
        children = set()
        for app in subdiv_by_pid.get(pid, []):
            for candidate in _parse_subdiv_pid_list(app.get("PID")):
                if candidate and candidate != pid:
                    children.add(candidate)
        if children:
            out[pid] = sorted(children)
    return out


def _evaluate_hrm_candidate(row: dict[str, Any], *, permits_by_pid: dict[str, dict[str, list[dict[str, Any]]]], subdiv_by_pid: dict[str, list[dict[str, Any]]], successors_by_pid: dict[str, list[str]], mode: str, suburban_exclude: set[str]) -> tuple[bool, list[str], dict[str, Any], str | None]:
    pid = _normalize_pid(row.get("pid"))
    sale_date = _parse_date(row.get("latest_sale_date"))
    sale_price = _float_or_none(row.get("latest_sale_price")) or 0
    related = list(dict.fromkeys([pid, *successors_by_pid.get(pid, [])]))
    post = {layer: [] for layer in ("building", "construction", "engineering", "landuse")}
    all_related = {layer: [] for layer in post}
    for layer in post:
        for rpid in related:
            for permit in permits_by_pid.get(layer, {}).get(rpid, []):
                d = _permit_date(permit)
                item = {**permit, "_date": d, "_pid_source": rpid}
                all_related[layer].append(item)
                if d and sale_date and sale_date <= d <= sale_date + timedelta(days=int(36 * 30.44)):
                    post[layer].append(item)
    subdiv_post = []
    for app in subdiv_by_pid.get(pid, []):
        d = _parse_date(app.get("SUBMITDATE") or app.get("DATE_OF_SUBMISSION"))
        if d and sale_date and sale_date <= d <= sale_date + timedelta(days=int(36 * 30.44)):
            subdiv_post.append({**app, "_date": d})

    if mode == "commercial":
        basis, qualifying = _commercial_basis(post, subdiv_post)
    else:
        basis, qualifying = _residential_basis(post, all_related, subdiv_post)

    community = _clean_text(row.get("community")).upper()
    if community in suburban_exclude and not ({"A", "B"} & set(basis)):
        if basis:
            return False, basis, {}, f"community '{community}' suburban-excluded; only criterion {','.join(basis)} hit (need A or B)"
    if not basis:
        any_activity = any(post[layer] for layer in post) or bool(subdiv_post)
        if not any_activity:
            return False, [], {}, "no permit or subdivision activity within 36 months post-sale"
        if mode == "residential" and _single_family_only(post):
            return False, [], {}, "only single-family/<=3-unit activity post-sale"
        return False, [], {}, "no inclusion criterion satisfied"

    denominator_units, denominator_source = _denominator_units(qualifying, subdiv_post)
    implied = round(sale_price / denominator_units, 2) if denominator_units else None
    strength = "high" if {"A", "B"} & set(basis) else "medium"
    dossier = {
        "subject_pid": pid,
        "successor_pids_walked": [p for p in related if p != pid],
        "aan": row.get("id"),
        "sale_date": str(sale_date) if sale_date else None,
        "sale_price": sale_price,
        "civic_address": row.get("address"),
        "community": row.get("community"),
        "zoning": row.get("zoning"),
        "qualification_basis": basis,
        "post_sale_permits": [_serialize_permit(p) for p in qualifying],
        "demolition_permits": [_serialize_permit(p) for p in (post["building"] + post["construction"]) if _clean_text(p.get("WORK_TYPE")).lower() in DEMOLITION_WORK_TYPES],
        "subdivision_apps": [_serialize_subdivision(a) for a in subdiv_post if (_int_or_none(a.get("SUBPRESUNIT")) or 0) >= DEV_UNIT_FLOOR or (mode == "commercial" and _has_commercial_text(a))],
        "denominator_units": denominator_units,
        "denominator_source": denominator_source,
        "implied_per_door": implied,
        "evidence_strength": strength,
    }
    return True, basis, dossier, None


def _residential_basis(post: dict[str, list[dict[str, Any]]], all_related: dict[str, list[dict[str, Any]]], subdiv_post: list[dict[str, Any]]) -> tuple[list[str], list[dict[str, Any]]]:
    basis, qualifying = [], []
    crit_a = [p for p in (post["building"] + post["construction"]) if _clean_text(p.get("WORK_TYPE")).lower() in QUALIFYING_NEW_BUILD_WORK_TYPES and max(_int_or_none(p.get("TOTAL_END_RESIDENTIAL_UNITS")) or 0, _int_or_none(p.get("NET_NEW_UNITS")) or 0) >= DEV_UNIT_FLOOR]
    if crit_a:
        basis.append("A"); qualifying.extend(crit_a)
    has_demo = any(_clean_text(p.get("WORK_TYPE")).lower() in DEMOLITION_WORK_TYPES for p in (post["building"] + post["construction"]))
    any_multi = any(_clean_text(p.get("WORK_TYPE")).lower() in QUALIFYING_NEW_BUILD_WORK_TYPES and max(_int_or_none(p.get("TOTAL_END_RESIDENTIAL_UNITS")) or 0, _int_or_none(p.get("NET_NEW_UNITS")) or 0) >= DEV_UNIT_FLOOR for p in (all_related["building"] + all_related["construction"]))
    if has_demo and any_multi:
        basis.append("B")
    crit_c = [a for a in subdiv_post if (_int_or_none(a.get("SUBPRESUNIT")) or 0) >= DEV_UNIT_FLOOR]
    if crit_c:
        basis.append("C")
    crit_d = [p for p in post["landuse"] if "DEVONLY" in _clean_text(p.get("PERMIT_NUMBER")).upper() and MULTI_UNIT_RE.search(_clean_text(p.get("WORK_DESCRIPTION"))) and not RES_DEV_EXCLUDE_RE.search(_clean_text(p.get("WORK_DESCRIPTION")))]
    if crit_d:
        basis.append("D"); qualifying.extend(crit_d)
    return list(dict.fromkeys(basis)), qualifying


def _commercial_basis(post: dict[str, list[dict[str, Any]]], subdiv_post: list[dict[str, Any]]) -> tuple[list[str], list[dict[str, Any]]]:
    basis, qualifying = [], []
    permit_hits = [p for p in (post["building"] + post["construction"] + post["engineering"] + post["landuse"]) if _has_commercial_text(p) and not _is_commercial_reject(p)]
    hard = [p for p in permit_hits if _clean_text(p.get("WORK_TYPE")).lower() in QUALIFYING_NEW_BUILD_WORK_TYPES]
    if hard:
        basis.append("A"); qualifying.extend(hard)
    if permit_hits and not hard:
        basis.append("D"); qualifying.extend(permit_hits)
    subdiv_hits = [a for a in subdiv_post if _has_commercial_text(a)]
    if subdiv_hits:
        basis.append("C")
    return list(dict.fromkeys(basis)), qualifying


def _has_commercial_text(row: dict[str, Any]) -> bool:
    text = " ".join(_clean_text(row.get(k)) for k in ("WORK_DESCRIPTION", "TYPE_OF_STRUCTURE", "PROPLANDUSE", "DESCRIPACT", "Permit_Name", "APP_NAME"))
    return bool(COMMERCIAL_RE.search(text))


def _is_commercial_reject(row: dict[str, Any]) -> bool:
    text = " ".join(_clean_text(row.get(k)) for k in ("WORK_DESCRIPTION", "TYPE_OF_STRUCTURE", "WORK_TYPE", "PROPLANDUSE", "DESCRIPACT"))
    return bool(COMMERCIAL_REJECT_RE.search(text))


def _single_family_only(post: dict[str, list[dict[str, Any]]]) -> bool:
    permits = post["building"] + post["construction"]
    return bool(permits) and all((_int_or_none(p.get("TOTAL_END_RESIDENTIAL_UNITS")) or 0) <= 3 for p in permits)


def _denominator_units(qualifying: list[dict[str, Any]], subdiv_post: list[dict[str, Any]]) -> tuple[int | None, str | None]:
    units, source = 0, None
    for p in qualifying:
        # A permit qualifies on max(TOTAL_END_RESIDENTIAL_UNITS, NET_NEW_UNITS)
        # (see _residential_basis criterion A), so the per-door denominator must
        # consider both -- otherwise a permit that qualified via NET_NEW_UNITS
        # with no TOTAL_END yields denominator 0 and a wrong/absent per-door.
        end_u = _int_or_none(p.get("TOTAL_END_RESIDENTIAL_UNITS")) or 0
        net_u = _int_or_none(p.get("NET_NEW_UNITS")) or 0
        u = max(end_u, net_u)
        if u > units:
            field = "TOTAL_END_RESIDENTIAL_UNITS" if end_u >= net_u else "NET_NEW_UNITS"
            units, source = u, f"permit {p.get('PERMIT_NUMBER')} {field}"
    if units == 0:
        for a in subdiv_post:
            u = _int_or_none(a.get("SUBPRESUNIT")) or 0
            if u > units:
                units, source = u, f"subdivision {a.get('APP_NUM')} SUBPRESUNIT"
    return (units or None), source


def _serialize_permit(p: dict[str, Any]) -> dict[str, Any]:
    return {
        "permit_number": p.get("PERMIT_NUMBER"),
        "issued": str(p.get("_date")) if p.get("_date") else None,
        "work_type": p.get("WORK_TYPE"),
        "primary_work_scope": p.get("PRIMARY_WORK_SCOPE"),
        "work_description": p.get("WORK_DESCRIPTION"),
        "type_of_structure": p.get("TYPE_OF_STRUCTURE"),
        "existing_units": p.get("EXISTING_RESIDENTIAL_UNITS"),
        "end_units": p.get("TOTAL_END_RESIDENTIAL_UNITS"),
        "net_new_units": p.get("NET_NEW_UNITS"),
        "estimated_value": p.get("ESTIMATED_PROJECT_VALUE"),
        "civic": f"{p.get('CIVIC_NUMBER') or ''} {p.get('STREET_NAME') or ''}".strip(),
        "community": p.get("COMMUNITY"),
        "permit_status": p.get("PERMIT_STATUS"),
        "pid_source": p.get("_pid_source"),
        "source_url": HRM_EVIDENCE_LAYER_URLS.get("building") + f"?where=PERMIT_NUMBER%3D%27{p.get('PERMIT_NUMBER')}%27&f=json" if p.get("PERMIT_NUMBER") else None,
    }


def _serialize_subdivision(a: dict[str, Any]) -> dict[str, Any]:
    return {
        "app_num": a.get("APP_NUM"),
        "submitted": str(a.get("_date")) if a.get("_date") else None,
        "status": a.get("APPSTATUS"),
        "description": a.get("DESCRIPACT"),
        "location": a.get("LOCATION"),
        "proposed_units": a.get("SUBPRESUNIT"),
        "proposed_land_use": a.get("PROPLANDUSE"),
        "community": a.get("SUBCOMNAME") or a.get("GSA_NAME"),
        "zone": a.get("ZONE"),
        "pid_list": a.get("PID"),
    }


def _primary_export_row(row: dict[str, Any], dossier: dict[str, Any]) -> dict[str, Any]:
    return {
        "PID": row.get("pid"), "AAN": row.get("id"), "civic": row.get("address"), "community": row.get("community"),
        "zoning": row.get("zoning"), "acres": row.get("acres"), "sale_date": row.get("latest_sale_date"),
        "sale_price": row.get("latest_sale_price"), "qualification_basis": row.get("qualification_basis"),
        "denominator_units": dossier.get("denominator_units"), "implied_per_door": dossier.get("implied_per_door"),
        "evidence_strength": dossier.get("evidence_strength"),
    }


def _rejected_export_row(row: dict[str, Any], basis: list[str], reason: str | None) -> dict[str, Any]:
    return {"PID": row.get("pid"), "AAN": row.get("id"), "civic": row.get("address"), "community": row.get("community"), "zoning": row.get("zoning"), "acres": row.get("acres"), "sale_date": row.get("latest_sale_date"), "sale_price": row.get("latest_sale_price"), "basis_hit": ",".join(basis), "reason_code": reason or "rejected"}


def _write_evidence_exports(out_dir: Path, primary: list[dict[str, Any]], rejected: list[dict[str, Any]], evidence: list[dict[str, Any]], *, subject: dict[str, Any], radius_km: float | None) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    primary_path, rejected_path, evidence_path = out_dir / "primary.csv", out_dir / "rejected.csv", out_dir / "evidence.json"
    _write_csv(primary_path, primary)
    _write_csv(rejected_path, rejected)
    evidence_path.write_text(json.dumps({"subject": subject, "search_radius_km": radius_km, "date_window_months": 36, "evidence": evidence}, indent=2, default=str))
    run_id = out_dir.name
    return {
        "run_id": run_id,
        "primary_csv": "primary.csv",
        "rejected_csv": "rejected.csv",
        "evidence_json": "evidence.json",
        "download_urls": {
            name: f"/api/comparables/evidence/{quote(run_id)}/{name}"
            for name in ("primary.csv", "rejected.csv", "evidence.json")
        },
    }


def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    fields = sorted({key for row in rows for key in row}) or ["empty"]
    with path.open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            values = {key: row.get(key, "") for key in fields}
            values = {key: "'" + value if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')) else value
                      for key, value in values.items()}
            writer.writerow(values)


def evidence_export_root() -> Path:
    override = os.environ.get("PARCELSIGNAL_COMPARABLE_OUT_DIR") or os.environ.get("PARCELSIGNAL_REPORT_DIR")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[1] / "data" / "comparable_searches"


def _evidence_output_dir() -> Path:
    # Single path segment so the run id is directly addressable by the
    # evidence download endpoint.
    run_id = f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{hashlib.sha1(os.urandom(16)).hexdigest()[:8]}"
    return evidence_export_root() / run_id


def _normalize_pid(raw: Any) -> str:
    text = re.sub(r"[^\d]", "", str(raw or ""))
    return text.zfill(8) if text else ""


def _parse_subdiv_pid_list(raw: Any) -> list[str]:
    return [_normalize_pid(part) for part in re.split(r"[,;]", str(raw or "")) if _normalize_pid(part)]


def _permit_date(row: dict[str, Any]) -> date | None:
    return _parse_date(row.get("DATE_OF_PERMIT_ISSUANCE") or row.get("DATE_OF_SUBMISSION"))


def _parse_date(value: Any) -> date | None:
    if value in (None, ""):
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    try:
        if isinstance(value, (int, float)) or str(value).strip().isdigit() and len(str(value).strip()) >= 11:
            return datetime.utcfromtimestamp(int(float(value)) / 1000.0).date()
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except (ValueError, TypeError, OverflowError, OSError):
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d"):
            try:
                return datetime.strptime(str(value), fmt).date()
            except ValueError:
                continue
    return None


def _months_since(value: date, effective_date: date | None = None) -> int:
    today = effective_date or date.today()
    months = (today.year - value.year) * 12 + (today.month - value.month)
    if today.day < value.day:
        months -= 1
    return max(0, months)


# Cache each effective month separately; smoothing must not include future months.
_TIME_INDEX_TTL_SECONDS = 60.0
_time_index_cache: dict[tuple[str, str], tuple[float, dict[str, float]]] = {}


def _load_time_index(effective_date: date | None = None) -> dict[str, float]:
    """Month -> smoothed province-wide median sale/assessed ratio from the
    build-time market_trends table; the ratio basis controls for property mix
    so the index tracks market conditions, not sample composition."""
    if not db.database_ready():
        return {}
    now = time.monotonic()
    cutoff = (effective_date or date.today()).isoformat()[:7]
    with db.connection() as con:
        schema = str(con.execute("SELECT current_schema()").fetchone()[0])
        key = (schema, cutoff)
        cached = _time_index_cache.get(key)
        if cached and (now - cached[0]) < _TIME_INDEX_TTL_SECONDS:
            return cached[1]
        index: dict[str, float] = {}
        try:
            if _table_exists(con, "market_trends"):
                rows = con.execute(
                    "SELECT period, median_ratio, sales_count FROM market_trends"
                    " WHERE municipal_unit = 'ALL' AND median_ratio IS NOT NULL AND period <= %s ORDER BY period",
                    (cutoff,),
                ).fetchall()
                periods = [(str(row[0]), float(row[1])) for row in rows if row[1] is not None and int(row[2] or 0) >= 3]
                for position, (period, _ratio) in enumerate(periods):
                    window = [ratio for _period, ratio in periods[max(0, position - 1):position + 2]]
                    index[period] = round(statistics.median(window), 6)
        except Exception:
            index = {}
    _time_index_cache[key] = (now, index)
    return index


def _month_ordinal(month: str) -> int:
    return int(month[:4]) * 12 + int(month[5:7])


def _time_adjustment_factor(index: dict[str, float], sale_date: Any) -> float | None:
    if not index:
        return None
    sale = _parse_date(sale_date)
    if sale is None:
        return None
    months = sorted(index)
    latest = months[-1]
    key = f"{sale.year:04d}-{sale.month:02d}"
    base = index.get(key)
    if base is None:
        candidates = [month for month in months if abs(_month_ordinal(month) - _month_ordinal(key)) <= 6]
        if not candidates:
            return None
        nearest = min(candidates, key=lambda month: abs(_month_ordinal(month) - _month_ordinal(key)))
        base = index[nearest]
    if not base or base <= 0:
        return None
    return round(index[latest] / base, 4)


def _annotate_time_adjustment(results: list[dict[str, Any]], index: dict[str, float], effective_date: date | None = None) -> None:
    if effective_date:
        # Never use a future index month. No invented extrapolation.
        index = {k:v for k,v in index.items() if k <= effective_date.isoformat()[:7]}
    latest = max(index) if index else None
    for item in results:
        factor = _time_adjustment_factor(index, item.get("latest_sale_date"))
        price = _float_or_none(item.get("latest_sale_price"))
        item["time_adjustment_factor"] = factor
        item["time_adjusted_price"] = int(round(price * factor)) if factor and price else None
        item["time_index_basis"] = (
            f"Coarse province-wide median sale/assessed ratio index to {latest}; not an accepted submarket adjustment" if factor else None
        )


def _table_exists(con: Any, table_name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema = current_schema() AND table_name = %s",
        (table_name,),
    ).fetchone()
    return row is not None


def _first(attrs: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if attrs.get(key) not in (None, ""):
            return attrs[key]
    return None


def _select_expr(columns: set[str], name: str, aliases: tuple[str, ...]) -> str:
    expr = _coalesced_expr(columns, aliases)
    return f"{expr} AS {name}"


def _pg_num(expr: str) -> str:
    """Guarded tolerant numeric (::numeric) from a possibly-dirty text expression.

    Strip formatting, then cast ONLY when what remains is a well-formed number;
    otherwise fall back to 0. Stripping alone leaves stray signs/extra dots
    (e.g. "Lot 2-A" -> "2-", "$1.2M - $1.5M" -> "1.2-1.5") that still abort a
    ::numeric cast, so one dirty free-text row would 500 the whole statement.
    """
    cleaned = f"regexp_replace(({expr})::text, '[^0-9.-]', '', 'g')"
    return f"(CASE WHEN {cleaned} ~ '^-?[0-9]*\\.?[0-9]+$' THEN {cleaned}::numeric ELSE 0 END)"


def _coalesced_expr(columns: set[str], aliases: tuple[str, ...]) -> str:
    exprs = [f"NULLIF({alias}, '')" for alias in aliases if alias in columns]
    if "attributes_json" in columns:
        exprs.extend(f"NULLIF((attributes_json::jsonb ->> '{alias}'), '')" for alias in aliases)
    if not exprs:
        return "''"
    return f"COALESCE({', '.join(exprs)}, '')"


def _numeric_expr(columns: set[str], aliases: tuple[str, ...]) -> str:
    return _pg_num(_coalesced_expr(columns, aliases))


def _add_numeric_band(where_parts: list[str], params: list[Any], expr: str, target: float | None, ratio: float, floor: float) -> None:
    if target is None or target <= 0:
        return
    low = max(0.0, target * (1 - ratio) - floor)
    high = target * (1 + ratio) + floor
    where_parts.append(f"(({expr}) IS NULL OR ({expr}) = 0 OR ({expr}) BETWEEN %s AND %s)")
    params.extend([low, high])


def _class_search_terms(class_token: str) -> list[str]:
    if class_token == "multi-family":
        return ["multi", "apartment", "residential"]
    if class_token == "mixed-use":
        return ["mixed", "commercial", "residential"]
    if class_token == "commercial":
        return ["commercial", "retail", "office"]
    if class_token == "land":
        return ["land", "vacant", "resource", "development"]
    if class_token == "residential":
        return ["residential", "single", "multi", "apartment"]
    return [class_token]


def _candidate_order_expr(columns: set[str]) -> str:
    permits = _numeric_expr(columns, _FIELD_ALIASES["permit_count"])
    permit_value = _numeric_expr(columns, _FIELD_ALIASES["permit_value_sum"])
    assessed = _numeric_expr(columns, _FIELD_ALIASES["assessed_value"])
    return f"(({permits}) * 100000000) + COALESCE(({permit_value}), 0) + COALESCE(({assessed}) / 20, 0) DESC"


def _subject_suggestion(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": record.get("id"),
        "address": record.get("address"),
        "pid": record.get("pid"),
        "municipality": record.get("municipality"),
        "community": record.get("community"),
        "property_type": record.get("property_type"),
        "acres": record.get("acres"),
        "space_sqft": record.get("space_sqft"),
        "units": record.get("units"),
        "assessed_value": record.get("assessed_value"),
        "lat": record.get("lat"),
        "lon": record.get("lon"),
        "source": record.get("source"),
    }


def _distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    earth_radius_km = 6371.0088
    dlat = radians(lat2 - lat1)
    dlon = radians(lon2 - lon1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2) ** 2
    return 2 * earth_radius_km * asin(sqrt(a))


def _recent_year(value: Any) -> bool:
    text = _clean_text(value)
    match = re.search(r"(20\d{2}|19\d{2})", text)
    if not match:
        return False
    return date.today().year - int(match.group(1)) <= 3


def _same_text(left: Any, right: Any) -> bool:
    return _clean_text(left).lower() == _clean_text(right).lower() and bool(_clean_text(left))


def _contains_text(left: Any, right: Any) -> bool:
    left_text = _clean_text(left).lower()
    right_text = _clean_text(right).lower()
    return bool(left_text and right_text and (left_text in right_text or right_text in left_text))


def _same_class(left: Any, right: Any) -> bool:
    return _class_token(left) == _class_token(right) and bool(_class_token(left))


def _related_class(left: Any, right: Any) -> bool:
    left_token = _class_token(left)
    right_token = _class_token(right)
    if not left_token or not right_token:
        return False
    residential_family = {"residential", "multi-family", "single-family"}
    if left_token in residential_family and right_token in residential_family:
        return True
    if "mixed-use" in {left_token, right_token} and ({left_token, right_token} & {"commercial", "residential", "multi-family"}):
        return True
    return left_token in right_token or right_token in left_token


def _class_token(value: Any) -> str:
    text = _clean_text(value).lower()
    if "development" in text and "land" in text:
        return "land"
    if "resource" in text or "forestry" in text or "agricultural" in text:
        return "land"
    if "multi" in text or "apartment" in text:
        return "multi-family"
    if "mixed" in text:
        return "mixed-use"
    if "commercial" in text or "retail" in text or "office" in text:
        return "commercial"
    if "land" in text or "vacant" in text:
        return "land"
    if "single" in text:
        return "single-family"
    if "residential" in text:
        return "residential"
    return text


def _float_or_none(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        parsed = float(str(value).replace(",", ""))
    except ValueError:
        return None
    # Reject nan/inf: float("nan")/float("1e999") parse without error, then
    # int(nan) raises ValueError and int(inf) raises OverflowError uncaught,
    # and a bare NaN/Infinity would serialize into invalid JSON responses.
    return parsed if math.isfinite(parsed) else None


def _int_or_none(value: Any) -> int | None:
    parsed = _float_or_none(value)
    return int(parsed) if parsed is not None else None


def _clean_text(value: Any) -> str:
    return " ".join(str(value or "").split())


def _normalized_lookup_text(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", _clean_text(value).lower())


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "comparable-report"
