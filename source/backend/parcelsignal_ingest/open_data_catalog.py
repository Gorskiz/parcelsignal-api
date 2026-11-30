"""Verified additions: access, attribution, display fields and matching rules."""
from __future__ import annotations

HRM = 'https://services2.arcgis.com/11XBiaBYA9Ep0yNJ/arcgis/rest/services/'
DAWSON = 'https://dawson.novascotia.ca/arcgis/rest/services/'
NS_LICENSE = 'https://novascotia.ca/opendata/licence.asp'
CANADA_LICENSE = 'https://open.canada.ca/en/open-government-licence-canada'
HRM_LICENSE = 'https://www.halifax.ca/home/open-data/open-data-licence'


def layer(id, name, path, group, note, fields, *, source='fletcher_meb', radius=0, vintage=None, landing=None, where='1=1'):
    url = path if path.startswith('https:') else (HRM if source == 'hrm_open_data' else DAWSON) + path
    return dict(id=id, name=name, url=url, source_id=source, priority=950, group=group,
                note=note, fields=fields, radius_m=radius, vintage=vintage, landing_url=landing or url,
                where=where, licence='Open Government Licence – Canada' if source == 'eccc_npri' else 'Halifax Open Data Licence' if source == 'hrm_open_data' else 'Open Government Licence – Nova Scotia',
                licence_url=CANADA_LICENSE if source == 'eccc_npri' else HRM_LICENSE if source == 'hrm_open_data' else NS_LICENSE)

DATASETS = [
    layer('hrm_halifax_water_permits', 'Halifax Water permits', 'PPLC_Issued_Halifax_Water_Permits/FeatureServer/0', 'Water and services',
          'Matched by the published PID. A permit does not confirm an active utility connection.',
          [('Permit_Number','Permit'),('Permit_Status','Status'),('Work_Type','Work type'),('Work_Description','Work'),('Date_of_Permit_Issuance','Issued'),('Most_Recent_Inspection','Inspection')], source='hrm_open_data'),
    layer('ns_water_well_logs','Water well logs','https://services.arcgis.com/TS1HHBYLM10d1SZH/arcgis/rest/services/hg_Water_Well_logs_h430ns_UT83/FeatureServer/0','Water and services',
          'Nearby historical wells are context, not a confirmed well on this property. Published georeference accuracy may exceed a parcel size; missing measurements are omitted.',
          [('WELLNUM','Well'),('DEPTH','Depth (m)'),('YIELD_LPM','Yield (L/min)'),('TYPE','Type'),('WATERUSE','Use'),('DATE','Constructed'),('GEOREF_A','Location accuracy (m)')], radius=500, vintage='January 2022 extract; construction through 2021',landing='https://novascotia.ca/natr/meb/download/dp430.asp'),
    layer('ns_abandoned_mine_openings','Abandoned mine openings','Hosted/Abandoned_Mine_Openings_Degree_of_Hazard_d010ns_ut83/FeatureServer/4','Environment and mining',
          'Historical inventory is incomplete. Proximity does not establish subsurface conditions or safety.',
          [('shaftid','Opening'),('name','Name'),('opening_ty','Opening type'),('degree_haz','Recorded hazard'),('protection','Protection'),('remediatio','Remediation')], radius=500, landing='https://data.novascotia.ca/d/adp2-jhvu'),
    layer('ns_underground_coal_workings','Underground coal workings','Hosted/Coal_Workings_n120ns_ut83/FeatureServer/0','Environment and mining',
          'Mapped surface projection of workings. This provides no mine depth or stability assessment.',
          [('coal_area','Coal area'),('name','Name'),('gcode_desc','Classification'),('mine_plans','Mine plans'),('version','Version')], vintage='Version 4, August 2024',landing='https://novascotia.ca/natr/meb/download/dp120.asp'),
    layer('ns_uranium_groundwater_risk','Uranium in bedrock groundwater','hg_uranium_risk_h529ns_UT83/MapServer/0','Water and services',
          'Regional groundwater class, not a measurement from this property. Verify with a water test.',
          [('lgnd_desc','Mapped class'),('gcode_desc','Geology'),('risk_type','Risk type'),('risk_media','Medium')],landing='https://data.novascotia.ca/d/w8ax-dtd5'),
    layer('ns_seawater_intrusion_vulnerability','Seawater intrusion vulnerability','Hosted/hg_seawater_intrusion_vulnerability_h483ns_ut83/FeatureServer/0','Water and services',
          'Regional model for unserviced coastal aquifers. A mapped class does not confirm salt contamination.',
          [('swi_eval','Vulnerability')],vintage='2013 model',landing='https://novascotia.ca/natr/meb/download/dp483.asp'),
    layer('hrm_regional_centre_far','Regional Centre floor area ratio','RC_Maximum_Floor_Area_Ratio/FeatureServer/0','Planning and infrastructure',
          'Regional Centre coverage only. FAR must be considered with all other zoning controls; it is not a buildout approval.',
          [('FAR','Maximum FAR'),('SOURCE','Plan source'),('MODDATE','Modified')],source='hrm_open_data'),
    layer('hrm_capital_projects','Capital projects','Capital_Projects/FeatureServer/0','Planning and infrastructure',
          'Includes historical projects. Check the project year and official record before treating work as upcoming.',
          [('PROJ_NAME','Project'),('YEAR','Year'),('CATEGORY','Category'),('WORK_DESC','Work'),('LOC_DESC','Location')],source='hrm_open_data',radius=1000),
    layer('hrm_bus_stops','Transit stops','Bus_Stops_2/FeatureServer/0','Nearby amenities',
          'Straight-line distance from the parcel boundary, not walking distance or service frequency. Verify stop status.',
          [('STOPNUMBER','Stop'),('LOCATION','Location'),('ACCESSIBLE','Accessibility'),('BUSSTATUS','Status')],source='hrm_open_data',radius=1000),
    layer('ns_mineral_exploration','Mineral exploration tenures','https://novarocmaps.novascotia.ca/arcgis/rest/services/NovaRoc/MapServer/1','Environment and mining',
          'Mineral tenure is separate from surface ownership. Verify status and expiry with the province.',
          [('TENURE_NUMBER_ID','Tenure'),('MINERAL_TENURE_STATUS_CODE','Status'),('GOOD_TO_DATE','Good to date'),('AREA_IN_HECTARES','Tenure area (ha)')],landing='https://data.novascotia.ca/d/t89m-756m'),
    layer('ns_mineral_leases','Mineral leases','https://novarocmaps.novascotia.ca/arcgis/rest/services/NovaRoc/MapServer/7','Environment and mining',
          'Mineral lease boundaries do not establish surface ownership or current extraction activity.',
          [('TENURE_NUMBER_ID','Tenure'),('MINERAL_TENURE_STATUS_CODE','Status'),('GOOD_TO_DATE','Good to date'),('AREA_IN_HECTARES','Lease area (ha)')],landing='https://data.novascotia.ca/d/t89m-756m'),
    layer('npri_facilities_ns_2024','NPRI reporting facilities','https://maps-cartes.ec.gc.ca/arcgis/rest/services/STB_DGST/NPRI/MapServer/0','Environment and mining',
          'Reporting-facility proximity does not establish contamination or exposure at the property.',
          [('NpriID','NPRI ID'),('FacilityName','Facility'),('CompanyName','Company'),('ReportYear','Reporting year'),('SectorDescriptionEn','Sector')],source='eccc_npri',radius=2000,vintage='2024 reviewed inventory',where="ProvinceCode='NS' AND ReportYear=2024",landing='https://open.canada.ca/data/en/dataset/3b7dd693-52dc-4e55-828f-37c8172f009b'),
]
for id, sid, name, fields, note, vintage in [
    ('ns_child_care','3j9v-yimg','Licensed childcare',[('facility_name','Facility'),('facility_type','Type'),('age_range','Ages'),('total_licence_capacity','Licensed capacity')],'Licensed capacity does not mean spaces are available. Verify availability with the facility.','Directory current to June 30, 2026'),
    ('ns_public_schools','iyap-ttn5','Public schools',[('school_name','School'),('start_grade','First grade'),('end_grade','Last grade'),('board_name','Board')],'Proximity does not establish catchment or enrolment eligibility.','2025–2026 school year'),
    ('ns_hospitals','tmfr-3h8a','Hospitals',[('facility','Facility'),('type','Type'),('town','Town')],'Listed primary sites do not confirm availability of a particular clinical service.',None),
]:
    DATASETS.append(dict(id=id,socrata_id=sid,name=name,source_id='nova_scotia_open_data',priority=950,group='Nearby amenities',note=note,fields=fields,radius_m=5000,vintage=vintage,url=f'https://data.novascotia.ca/resource/{sid}.json',landing_url=f'https://data.novascotia.ca/d/{sid}',licence='Open Government Licence – Nova Scotia',licence_url=NS_LICENSE,key_fields=[':id'],publisher_row_id=True))

DATASETS.append(dict(id='federal_contaminated_sites_ns',name='Federal contaminated sites inventory',
    source_id='tbs_fcsi',priority=950,group='Environment and mining',
    note='Federal inventory includes closed sites and investigations. Proximity is context, not evidence of contamination on this parcel. Sites without usable coordinates are retained in the source inventory.',
    fields=[('FederalSiteIdentifier','Site ID'),('name','Site'),('status','Status'),('status_description','Assessment / remediation'),('classification','Classification'),('LastModified','Record updated')],
    radius_m=2000,vintage=None,url='https://map-carte.tbs-sct.gc.ca/fcsi-rscf/oddo/fcsi-rscf.zip',
    landing_url='https://open.canada.ca/data/en/dataset/1d42f7b9-1549-40aa-8ac6-0e0302ff2902',
    licence='Open Government Licence – Canada',licence_url=CANADA_LICENSE))

BY_ID = {d['id']:d for d in DATASETS}
