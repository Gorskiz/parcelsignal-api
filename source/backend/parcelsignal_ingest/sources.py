"""Source metadata and public attribution language.

Every ``source_id`` that appears in ``cross_source_datasets`` (or other
ingested tables) must have an entry here — the /sources page and attribution
endpoints only surface registered sources, so a missing entry means the data
ships with no attribution at all.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping


DISCLAIMER_TEXT = (
    "ParcelSignal uses public and licensed source material to help professionals "
    "triage property research. Source providers do not endorse ParcelSignal, its "
    "products, or any analysis derived from the data. Records may be delayed, "
    "incomplete, transformed, or incorrect; verify material decisions against the "
    "official source of record."
)

NS_OGL_NAME = "Open Government Licence – Nova Scotia"
NS_OGL_URL = "https://novascotia.ca/opendata/licence.asp"
GEONOVA_LICENCE_NAME = "GeoNOVA Open Map Services Licence"
GEONOVA_LICENCE_URL = "https://nsgiwa.novascotia.ca/documents/licenses/open/MapServicesLicenseOpen.pdf"

# The 2026-07 municipal ArcGIS expansion has no machine-readable licence pages;
# the operator verified reuse terms manually on 2026-07-20 (see
# docs/open-data-gap-analysis-2026-07.md). Attribution, non-endorsement, and
# official-record warnings must stay on every product surface.
MUNICIPAL_TERMS_NOTE = (
    "Review municipal terms for each layer. Retain "
    "attribution and non-endorsement positioning."
)


@dataclass(frozen=True)
class SourceMetadata:
    source_id: str
    name: str
    publisher: str
    homepage_url: str
    attribution: str
    update_cadence: str
    license_name: str
    license_url: str
    license_note: str
    official_record_warning: str


def _municipal_arcgis(
    source_id: str,
    name: str,
    publisher: str,
    homepage_url: str,
    datasets: str,
    warning_subject: str,
) -> SourceMetadata:
    return SourceMetadata(
        source_id=source_id,
        name=name,
        publisher=publisher,
        homepage_url=homepage_url,
        attribution=f"Contains information made available through {publisher} ArcGIS services.",
        update_cadence=f"Updated in line with {publisher}'s publishing schedule. Datasets used: {datasets}.",
        license_name="",
        license_url="",
        license_note=MUNICIPAL_TERMS_NOTE,
        official_record_warning=f"{warning_subject} must be verified with {publisher} or the applicable authority before reliance.",
    )


PVSC = SourceMetadata(
    source_id="pvsc_assessment_roll",
    name="PVSC Assessment Roll (datazONE)",
    publisher="Property Valuation Services Corporation",
    homepage_url="https://www.thedatazone.ca/",
    attribution="Contains information sourced from Property Valuation Services Corporation public assessment resources published on datazONE.",
    update_cadence="Annual assessment roll; sales history and property characteristic datasets refresh monthly on datazONE.",
    license_name="Open Data and Information Government Licence – PVSC and Participating Municipalities",
    license_url="https://www.pvsc.ca/sites/default/files/shared/Open%20Data%20and%20Information%20Government%20Licence%20-%20PVSC%20and%20Participating%20Municipalities.pdf",
    license_note="Open licence permits commercial reuse with attribution; retain attribution and non-endorsement positioning.",
    official_record_warning="Assessment values and parcel attributes must be verified with PVSC or the applicable official record before reliance.",
)


NS_OPEN_DATA = SourceMetadata(
    source_id="nova_scotia_open_data",
    name="Nova Scotia Open Data Portal",
    publisher="Province of Nova Scotia",
    homepage_url="https://data.novascotia.ca/",
    attribution="Contains information licensed under the Open Government Licence – Nova Scotia.",
    update_cadence="Varies by dataset; freshness is tracked for each source.",
    license_name=NS_OGL_NAME,
    license_url=NS_OGL_URL,
    license_note="Open Government Licence – Nova Scotia permits commercial reuse with attribution; retain attribution and non-endorsement positioning.",
    official_record_warning="Provincial records must be verified with the publishing department or the applicable official record before reliance.",
)


NSGIWA_GEONOVA = SourceMetadata(
    source_id="nsgiwa_geonova",
    name="GeoNOVA Provincial Map Services",
    publisher="Province of Nova Scotia (GeoNOVA)",
    homepage_url="https://geonova.novascotia.ca/",
    attribution="Contains information from GeoNOVA open map services: designated flood risk areas (Flood Damage Reduction Program), the provincial wetland inventory, arsenic-in-well-water risk zones, and surficial aquifer mapping.",
    update_cadence="Provincial map services maintained by GeoNOVA; hazard layers are harvested for per-parcel screening.",
    license_name=GEONOVA_LICENCE_NAME,
    license_url=GEONOVA_LICENCE_URL,
    license_note="Confirm the terms for the specific map service and download format.",
    official_record_warning="Hazard and constraint screening layers are planning-scale mapping and must be verified with the province or a site assessment before reliance.",
)


NS_NATURAL_RESOURCES = SourceMetadata(
    source_id="fletcher_meb",
    name="NS Natural Resources Geoscience Map Services",
    publisher="Nova Scotia Natural Resources (Mineral Resources Branch)",
    homepage_url="https://novascotia.ca/natr/meb/",
    attribution="Contains geoscience mapping, well logs, mine openings, coal workings, groundwater screening and mineral tenures published by Nova Scotia Natural Resources, licensed under the Open Government Licence – Nova Scotia.",
    update_cadence="Published geoscience compilations; updated when the province revises the underlying digital products.",
    license_name=NS_OGL_NAME,
    license_url=NS_OGL_URL,
    license_note="Open Government Licence – Nova Scotia permits commercial reuse with attribution; retain attribution and non-endorsement positioning.",
    official_record_warning="Geoscience mapping is regional-scale and must be verified with a site assessment before reliance.",
)


NSPRD_PARCEL_FABRIC = SourceMetadata(
    source_id="nsprd_parcel_fabric",
    name="Nova Scotia Property Records Database Parcel Fabric",
    publisher="Service Nova Scotia (GeoNOVA)",
    homepage_url="https://geonova.novascotia.ca/",
    attribution="Contains parcel boundary information from the Nova Scotia Property Records Database published by Service Nova Scotia.",
    update_cadence="Provincial parcel fabric is mirrored locally for map boundaries; spatial PID linkages are rebuilt separately. The source update date reflects the latest parcel mirror sync.",
    license_name="Restricted data use licence",
    license_url="https://nsgiwa.novascotia.ca/documents/licenses/MapService/RestrictedMapServicesLicenseNSPRD.pdf",
    license_note="The map-service licence permits viewing subject to prior disclaimer acceptance. Contact the Province for other uses.",
    official_record_warning="Parcel boundaries and PID linkages must be verified against the official land registry before reliance.",
)


HRM_OPEN_DATA = SourceMetadata(
    source_id="hrm_open_data",
    name="Halifax Regional Municipality Open Data",
    publisher="Halifax Regional Municipality",
    homepage_url="https://catalogue-hrm.opendata.arcgis.com/",
    attribution="Contains information made available through Halifax Regional Municipality open data services.",
    update_cadence="HRM feature services are checked regularly; permits, planning applications, zoning, tax, rental registry, heritage, and hazard overlay datasets are harvested.",
    license_name="Halifax Open Data Licence",
    license_url="https://www.halifax.ca/home/open-data/open-data-licence",
    license_note="Halifax Open Data Licence permits reuse with attribution; retain attribution and non-endorsement positioning.",
    official_record_warning="Permit, civic address, and geospatial records must be verified with HRM or the applicable authority before reliance.",
)


CBRM_ARCGIS = SourceMetadata(
    source_id="cbrm_arcgis",
    name="Cape Breton Regional Municipality Open Data",
    publisher="Cape Breton Regional Municipality",
    homepage_url="https://data-cbrm.opendata.arcgis.com/",
    attribution="Contains information made available through Cape Breton Regional Municipality open data and planning ArcGIS services.",
    update_cadence="Updated in line with CBRM's publishing schedule. Datasets used: parcels, civic addresses, buildings, zoning, permits, surplus property, traffic counts.",
    license_name="",
    license_url="",
    license_note="Verify the item-specific rights with the publisher.",
    official_record_warning="Permit, parcel, and zoning records must be verified with CBRM or the applicable authority before reliance.",
)


KINGS_ARCGIS = _municipal_arcgis(
    "kings_arcgis",
    "Municipality of the County of Kings Public Atlas",
    "Municipality of the County of Kings",
    "https://www.countyofkings.ca/",
    "civic addresses, parcels, ESA and floodplain overlays, zoning, development agreements",
    "Zoning, overlay, and development agreement records",
)

EAST_HANTS_ARCGIS = _municipal_arcgis(
    "east_hants_arcgis",
    "Municipality of East Hants Open Data",
    "Municipality of East Hants",
    "https://www.easthants.ca/",
    "planning and development applications, development agreements, land use, zoning",
    "Planning, zoning, and land-use records",
)

CUMBERLAND_ARCGIS = _municipal_arcgis(
    "cumberland_arcgis",
    "Municipality of the County of Cumberland Open Data",
    "Municipality of the County of Cumberland",
    "https://www.cumberlandcounty.ns.ca/",
    "zoning",
    "Zoning records",
)

ANNAPOLIS_ARCGIS = _municipal_arcgis(
    "annapolis_arcgis",
    "Municipality of the County of Annapolis Open Data",
    "Municipality of the County of Annapolis",
    "https://annapoliscounty.ca/",
    "land-use bylaw zoning",
    "Zoning records",
)

COLCHESTER_ARCGIS = _municipal_arcgis(
    "colchester_arcgis",
    "Municipality of the County of Colchester Open Data",
    "Municipality of the County of Colchester",
    "https://colchester.ca/",
    "land-use zoning, future land use, civic addresses",
    "Zoning and land-use records",
)

TRURO_ARCGIS = _municipal_arcgis(
    "truro_arcgis",
    "Town of Truro Open Data",
    "Town of Truro",
    "https://www.truro.ca/",
    "zoning, development applications and agreements, flood overlays, civic addresses",
    "Zoning, development, and flood overlay records",
)

WEST_HANTS_ARCGIS = _municipal_arcgis(
    "west_hants_arcgis",
    "West Hants Regional Municipality Open Data",
    "West Hants Regional Municipality",
    "https://www.westhants.ca/",
    "zoning, land use, permit points, civic addresses",
    "Zoning, land-use, and permit records",
)

PICTOU_ARCGIS = _municipal_arcgis(
    "pictou_arcgis",
    "Municipality of the County of Pictou Open Data",
    "Municipality of the County of Pictou",
    "https://munpict.ca/",
    "building permits, zoning, civic addresses",
    "Permit and zoning records",
)

NEW_GLASGOW_ARCGIS = _municipal_arcgis(
    "new_glasgow_arcgis",
    "Town of New Glasgow Open Data",
    "Town of New Glasgow",
    "https://www.newglasgow.ca/",
    "zoning, future land use, floodplain",
    "Zoning and floodplain records",
)

EDPC_ARCGIS = _municipal_arcgis(
    "edpc_arcgis",
    "Eastern District Planning Commission Open Data",
    "Eastern District Planning Commission",
    "https://edpc.ca/",
    "Antigonish zoning and floodplain overlay; civic addresses and properties for Antigonish, Inverness, Richmond, and Victoria counties",
    "Zoning, overlay, and civic address records",
)

LUNENBURG_TOWN_ARCGIS = _municipal_arcgis(
    "lunenburg_town_arcgis",
    "Town of Lunenburg Open Data",
    "Town of Lunenburg",
    "https://www.explorelunenburg.ca/",
    "zoning, civic addresses, development agreement parcels, flood zones, heritage properties",
    "Zoning, heritage, and flood zone records",
)

MODL_ARCGIS = _municipal_arcgis(
    "modl_arcgis",
    "Municipality of the District of Lunenburg Open Data",
    "Municipality of the District of Lunenburg",
    "https://www.modl.ca/",
    "zoning, properties, inland flooding studies",
    "Zoning and flood study records",
)

BRIDGEWATER_ARCGIS = _municipal_arcgis(
    "bridgewater_arcgis",
    "Town of Bridgewater Open Data",
    "Town of Bridgewater",
    "https://www.bridgewater.ca/",
    "active planning applications",
    "Planning application records",
)

YARMOUTH_ARCGIS = _municipal_arcgis(
    "yarmouth_arcgis",
    "Town of Yarmouth Open Data",
    "Town of Yarmouth",
    "https://www.townofyarmouth.ca/",
    "land-use bylaw zoning, civic addresses",
    "Zoning records",
)


CMHC_RENTAL_SURVEY = SourceMetadata(
    source_id="cmhc_rental_market_survey",
    name="CMHC Rental Market Survey",
    publisher="Canada Mortgage and Housing Corporation",
    homepage_url="https://www03.cmhc-schl.gc.ca/hmip-pimh/",
    attribution="Contains information from the CMHC Rental Market Survey published on the Housing Market Information Portal.",
    update_cadence="Annual October survey, typically published each January.",
    license_name="CMHC Terms and Conditions",
    license_url="https://www.cmhc-schl.gc.ca/about-us/terms-conditions",
    license_note="Review terms for the specific CMHC export and proposed use.",
    official_record_warning="Vacancy and rent figures are survey aggregates and must be verified against CMHC publications before reliance.",
)


PARCELSIGNAL_DERIVED = SourceMetadata(
    source_id="parcelsignal_derived",
    name="ParcelSignal Derived Layers",
    publisher="ParcelSignal (derived from provincial open data)",
    homepage_url="https://data.novascotia.ca/d/7pnv-7sdm",
    attribution="Provincial heritage register records (Open Government Licence – Nova Scotia) geocoded by ParcelSignal using Wikidata and OpenStreetMap Nominatim. Geocoded coordinates include data © OpenStreetMap contributors.",
    update_cadence="Rebuilt when the provincial heritage register or geocoding inputs change.",
    license_name="ODbL (OpenStreetMap-derived coordinates)",
    license_url="https://www.openstreetmap.org/copyright",
    license_note="Base records under the Open Government Licence – Nova Scotia; OSM-derived coordinates under the Open Database Licence with attribution to OpenStreetMap contributors.",
    official_record_warning="Derived coordinates are approximate and must be verified against the provincial heritage register before reliance.",
)


USER_MLS = SourceMetadata(
    source_id="user_mls",
    name="User-supplied MLS data",
    publisher="Uploaded by the account holder from their own MLS system (e.g. NSAR/Paragon)",
    homepage_url="",
    attribution="User-supplied MLS export imported under the account holder's own MLS licence; not sourced from public open data.",
    update_cadence="Imported on demand by the account holder; ParcelSignal does not refresh or verify MLS records.",
    license_name="",
    license_url="",
    license_note=(
        "User-supplied MLS data is licensed to the uploading account only. It is stored separately from "
        "ParcelSignal open-data tables, is never shown to other accounts or public endpoints, and is excluded "
        "from open-data exports. It may appear only in that account's comparable results and report packets, "
        "clearly labelled as user-supplied MLS data."
    ),
    official_record_warning="MLS records are supplied and licensed by the account holder and must be verified against their MLS system of record before reliance.",
)


NPRI = SourceMetadata(
    source_id="eccc_npri", name="National Pollutant Release Inventory",
    publisher="Environment and Climate Change Canada",
    homepage_url="https://www.canada.ca/en/environment-climate-change/services/national-pollutant-release-inventory.html",
    attribution="Contains information licensed under the Open Government Licence – Canada, from Environment and Climate Change Canada's National Pollutant Release Inventory.",
    update_cadence="Annual reporting; the facility map currently represents reviewed 2024 records.",
    license_name="Open Government Licence – Canada",
    license_url="https://open.canada.ca/en/open-government-licence-canada",
    license_note="Retain attribution and non-endorsement positioning.",
    official_record_warning="Facility proximity does not establish property contamination or exposure. Verify the reporting year and official record.",
)


FCSI = SourceMetadata(
    source_id="tbs_fcsi", name="Federal Contaminated Sites Inventory",
    publisher="Treasury Board of Canada Secretariat",
    homepage_url="https://www.tbs-sct.gc.ca/fcsi-rscf/home-accueil-eng.aspx",
    attribution="Contains information licensed under the Open Government Licence – Canada, from the Treasury Board of Canada Secretariat Federal Contaminated Sites Inventory.",
    update_cadence="Federal reporting inventory; status and record modification dates are retained.",
    license_name="Open Government Licence – Canada",
    license_url="https://open.canada.ca/en/open-government-licence-canada",
    license_note="Retain attribution and non-endorsement positioning.",
    official_record_warning="Includes closed sites and investigations. Nearby federal sites do not establish property contamination; verify status and official records.",
)


SOURCES: Mapping[str, SourceMetadata] = {
    source.source_id: source
    for source in (
        PVSC,
        NS_OPEN_DATA,
        NPRI,
        FCSI,
        NSGIWA_GEONOVA,
        NSPRD_PARCEL_FABRIC,
        NS_NATURAL_RESOURCES,
        HRM_OPEN_DATA,
        CBRM_ARCGIS,
        ANNAPOLIS_ARCGIS,
        BRIDGEWATER_ARCGIS,
        COLCHESTER_ARCGIS,
        CUMBERLAND_ARCGIS,
        EAST_HANTS_ARCGIS,
        EDPC_ARCGIS,
        KINGS_ARCGIS,
        LUNENBURG_TOWN_ARCGIS,
        MODL_ARCGIS,
        NEW_GLASGOW_ARCGIS,
        PICTOU_ARCGIS,
        TRURO_ARCGIS,
        WEST_HANTS_ARCGIS,
        YARMOUTH_ARCGIS,
        CMHC_RENTAL_SURVEY,
        PARCELSIGNAL_DERIVED,
        USER_MLS,
    )
}


def source_attribution_payload() -> dict[str, object]:
    """Return source metadata suitable for API responses or public pages."""

    return {
        "disclaimer": DISCLAIMER_TEXT,
        "sources": [source.__dict__ for source in SOURCES.values()],
    }
