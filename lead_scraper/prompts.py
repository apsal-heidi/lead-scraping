"""Prompt and output schema for the extraction call (PLAN 5.1 step 3, 5.2).

The field guide is deliberately one page: in Berlin a long prompt made the model skip fields.
Everything that code can check or decide (quote slicing, scope wording, unit words, indirect
providers, page age) is left to checks.py, so the prompt only says what to look for.
"""
from __future__ import annotations

from .core import BILLING, CONTRACT_SIGNAL, METER_SETUP, PHONE_TYPE, QUALIFIER, ROLES, SCOPE, SEGMENTS, UNIT_TYPE

SERVICES = ('residential_management', 'broker_only', 'commercial_only', 'cleaning_only',
            'metering_service', 'not_property_manager', 'unclear')
CARETAKER_ROLES = ('manages', 'meter_access', 'neither')
FACT_KPIS = (1, 2, 5, 6, 7, 8, 10, 11, 12, 13, 14, 15)
DIGITAL_KINDS = ('tool', 'process', 'wording')
OWNERSHIP = ('group', 'vc_pe_owned')
EVENTS = ('takeover', 'merger', 'shareholder_change', 'new_managing_director', 'renaming', 'seat_change', 'other')

FIELD_GUIDE = """You read the German web pages of ONE property-management company (Hausverwaltung,
Wohnungsunternehmen, Genossenschaft) and return facts as JSON. Each line of input is
"[pN:bM] text"; ref = "pN:bM" of the block the fact comes from. quote = 3-25 words copied
EXACTLY (same spelling) from that one block, containing the value. No ellipses, no paraphrase.
Only facts about THIS company. If a fact is not stated, leave it out. A wrong fact is worse
than a missing one. Unused fields = null.

FACTS (kpi):
1 Portfolio size: number of apartments managed/owned. number exactly as printed (no adding up
  of several numbers), qualifier exact/approx ("ca.", "rund")/at_least ("über", "mehr als").
  Only Wohnungen/Wohneinheiten/Einheiten; never Stellplätze, Garagen, Gewerbe-only, Objekte/Häuser.
  scope: company; group (Unternehmensgruppe/Konzern total); region (all members/region total).
  geography as written or null.
  Only the company's OWN total of managed/owned flats ("wir verwalten/betreuen/bewirtschaften ...",
  "Bestand von ..."). NOT KPI 1, leave out: reference/project examples ("3 Immobilien im ...-Viertel
  mit 40 Einheiten", Referenzen), one building, quarter or street, service thresholds ("ab 30 Einheiten"),
  networks (Wärmenetz, Glasfaser, angeschlossene Wohnungen), built/sold/new units (gebaut, realisiert).
  Scale words: "41 Tsd" = 41000, "2,5 Mio" = 2500000; number = full value.
2 Segment, one fact each: WEG (WEG-/Wohnungseigentumsverwaltung), rental (Mietverwaltung,
  Mietshäuser), own_stock (own housing stock: Genossenschaft, Wohnungsunternehmen, Eigenbestand).
5 Meter reading: not_remote_readable (Ableser, Ablesetermin, Zutritt zur Wohnung for reading),
  retrofit_planned (Umrüstung auf Funk/fernablesbare Zähler announced), remote_readable (Funk,
  fernablesbar). building_group if the page limits it. Rauchwarnmelder are NOT meters.
6 Meter provider: metering company (ista, Techem, Brunata-Metrona, Minol, Kalo, ...) or in_house.
  Report it even from a Datenschutz page or a list of examples; code marks those as indirect.
7 Contract end with the metering provider: end_date (date YYYY-MM-DD or YYYY), switch_intent
  (announced change of provider), tender (Ausschreibung). Rare; never guess.
8 Billing (Heiz-/Betriebskostenabrechnung): in_house, external_provider (provider if named),
  mixed (part in-house, part external).
11 ERP / property-management software this company works with (Domus, Haufe PowerHaus, Haufe axera,
  iX-Haus, Wodis, RELion, SAP, Karthago, Immoware24, Hausperfekt, objego, WinCASA, ...): erp = name
  as written. Often in job ads ("Kenntnisse in Domus"). Not tenant portals/apps, not DATEV/Office.
10 Association membership: VDIV (+ Landesverband), BVI, BBU, VNW, VdW Bayern, vbw, GdW,
  Haus & Grund, IVD, other name as written. From "Mitglied im ..." text or logo alt text.
Context (also from news, trade media, register notices, acquirer or software-vendor pages, when
they clearly name THIS company):
12 Digitalisation: kind tool (named portal/app: casavi, facilioo, Kundenportal, Mieter-App),
  process (online/hybrid owners' meeting, digital invoices, paperless office), wording
  ("Digitalisierung", "innovativ", "digitale Verwaltung").
13 Office in another city: city of a branch/office of this company (not managed buildings).
14 Ownership: owner = parent company or buyer as written ("Ein Unternehmen der X", "übernommen
  von X", Gesellschafter X GmbH); ownership group, or vc_pe_owned if the buyer is a VC- or
  private-equity-funded firm (Buena, hallo theo, Odevo/Erste Hausverwaltung, COTINGA); date.
15 Legal event in the last 5 years: event takeover, merger, shareholder_change,
  new_managing_director, renaming, seat_change, other; date (YYYY-MM or YYYY); owner = buyer or new
  name if any. publisher = the news site/publisher for 12-15 from other sites.
"Unsere Kunden"/references are never facts about this company's customers or providers.

CONTACTS: every named person working for the company. person = name as printed (must be in
the quote). role: building_manager (Verwalter, Immobilienverwalter, WEG-/Mietverwalter,
Objektbetreuer, Bestandsbetreuer, Kundenbetreuer, Mieterbetreuer/Mieterbetreuung, Hausbewirtschafter,
Sachbearbeiter WEG-/Mietverwaltung, a person listed under a "Verwaltung" team), billing_staff (Betriebs-/Heizkostenabrechnung,
Hausgeld), head_of_department (Leiter WEG/Miet-/Bestandsverwaltung, Technik), CEO_owner
(Geschäftsführer, Inhaber, Vorstand), staff (anyone else, also HR/Personal/Recruiting/Talent,
Kommunikation/PR/Presse/Marketing, IT/Digital, Assistenz, Empfang, trainees). role_text = the
designation printed with the person, as written; never an Impressum label ("Vertreten durch", "Inh.",
"Verantwortlich"), a qualification (Dipl.-Ing., Architekt, Immobilienkauffrau (IHK)) or a company
name; null if there is none. mgmt_type
WEG/rental/own_stock only if stated. responsibility: buildings, addresses or districts as
written. phone/email only if printed next to THIS person in the same block; not the office
main line. phone_type mobile/direct_dial (Durchwahl)/other. owner_is_manager true only if the
page says the owner/Geschäftsführer is also the Verwalter/Objektbetreuer.

WEBSITE CHECK: services = what the company does: residential_management (manages flats; also
if it sells/lets as well), broker_only (only Verkauf/Vermietung/Makler, no Verwaltung),
commercial_only (only Gewerbe/Büro), cleaning_only (Gebäudereinigung only), metering_service
(it IS a Messdienst/Ablesefirma), not_property_manager (another business with no real-estate
management at all: shop, showroom, trade, lawyer, insurer, nursing home, software, ...), unclear.
Developers/Bauträger, investors and holdings = unclear (they may manage what they built or own).
Parked, placeholder, empty or private sites, or pages about a different company = unclear.
For anything but residential_management/unclear give ref+quote showing what the company does. caretaker_firm = Hausmeisterservice/Hausbetreuung firm; then caretaker_role:
manages (also manages buildings), meter_access (coordinates meter reading access), neither;
with ref+quote."""


def _nullable_enum(values) -> dict:
    return {'type': ['string', 'null'], 'enum': [*values, None]}


def _obj(props: dict) -> dict:
    return {'type': 'object', 'additionalProperties': False, 'properties': props,
            'required': list(props)}


NSTR = {'type': ['string', 'null']}

FACT_SCHEMA = _obj({
    'kpi': {'type': 'integer', 'enum': list(FACT_KPIS)},
    'ref': {'type': 'string'},
    'quote': {'type': 'string'},
    'number': {'type': ['integer', 'null']},
    'qualifier': _nullable_enum(QUALIFIER),
    'unit_type': _nullable_enum(UNIT_TYPE),
    'scope': _nullable_enum(SCOPE),
    'geography': NSTR,
    'segment': _nullable_enum(SEGMENTS),
    'setup': _nullable_enum(METER_SETUP),
    'building_group': NSTR,
    'provider': NSTR,
    'signal': _nullable_enum(CONTRACT_SIGNAL),
    'date': NSTR,
    'billing': _nullable_enum(BILLING),
    'association': NSTR,
    'erp': NSTR,
    'kind': _nullable_enum(DIGITAL_KINDS),
    'city': NSTR,
    'ownership': _nullable_enum(OWNERSHIP),
    'owner': NSTR,
    'event': _nullable_enum(EVENTS),
    'publisher': NSTR,
})

CONTACT_SCHEMA = _obj({
    'person': {'type': 'string'},
    'role': {'type': 'string', 'enum': list(ROLES)},
    'role_text': NSTR,
    'mgmt_type': _nullable_enum(SEGMENTS),
    'responsibility': NSTR,
    'phone': NSTR,
    'phone_type': _nullable_enum(PHONE_TYPE),
    'email': NSTR,
    'owner_is_manager': {'type': 'boolean'},
    'ref': {'type': 'string'},
    'quote': {'type': 'string'},
})

WEBSITE_SCHEMA = _obj({
    'services': {'type': 'string', 'enum': list(SERVICES)},
    'ref': NSTR,
    'quote': NSTR,
    'caretaker_firm': {'type': 'boolean'},
    'caretaker_role': _nullable_enum(CARETAKER_ROLES),
    'caretaker_ref': NSTR,
    'caretaker_quote': NSTR,
})

OUTPUT_SCHEMA = _obj({
    'facts': {'type': 'array', 'items': FACT_SCHEMA},
    'contacts': {'type': 'array', 'items': CONTACT_SCHEMA},
    'website_check': WEBSITE_SCHEMA,
})


def text_format() -> dict:
    """`text` parameter for responses.create (Structured Outputs, strict)."""
    return {'format': {'type': 'json_schema', 'name': 'lead_facts', 'strict': True,
                       'schema': OUTPUT_SCHEMA}}
