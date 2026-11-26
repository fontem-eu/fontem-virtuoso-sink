# pylint: disable=too-many-lines
# One renderer per event type lives here on purpose: the Triple/_iri/_lit
# primitives are module-private and a split would either cycle or export them.
"""Event payload → Turtle triples renderers.

Each entity event type maps to a small render function that
returns a list of (subject_iri, predicate_iri, value) triples.
The sink accumulates triples per target graph and flushes them
as Turtle when the Begin/EndGraphReplace bracket closes.

Add new event types by:
  1. Add a function ``render_<event_type>(payload) -> list[Triple]``
  2. Register it in ``RENDERERS``.

Returning ``None`` for an event type means "the sink ignores
this event for Virtuoso". Useful for control events (Begin/End)
which the sink handles structurally rather than as triples.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Callable

from fontem_event_schemas.integrity import contract_red_flags
from fontem_event_schemas.securities import is_fund_security_type

FONTEM = "http://data.fontem.eu/ontology#"
RDFS_LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
SKOS_ALT_LABEL = "http://www.w3.org/2004/02/skos/core#altLabel"
WDT_P17 = "http://www.wikidata.org/prop/direct/P17"  # country
XSD_DATE = "http://www.w3.org/2001/XMLSchema#date"
XSD_DECIMAL = "http://www.w3.org/2001/XMLSchema#decimal"
XSD_GYEAR = "http://www.w3.org/2001/XMLSchema#gYear"
XSD_BOOLEAN = "http://www.w3.org/2001/XMLSchema#boolean"
XSD_INTEGER = "http://www.w3.org/2001/XMLSchema#integer"

OWL_SAME_AS = "http://www.w3.org/2002/07/owl#sameAs"


@dataclass(frozen=True)
class Triple:
    s: str  # subject IRI
    p: str  # predicate IRI
    o: str  # object: full IRI or already-formatted Turtle literal
    is_literal: bool = False


_QUOTE = None  # cached at module level via the helper below


def _percent_encode_iri(s: str) -> str:
    """Lazily import urllib.parse.quote on first use so the module
    import path stays cheap; cached for subsequent calls."""
    global _QUOTE  # pylint: disable=global-statement
    if _QUOTE is None:
        from urllib.parse import quote  # pylint: disable=import-outside-toplevel
        _QUOTE = quote
    return _QUOTE(s, safe="%:/?#[]@!$&\'()*+,;=._-~")


def _iri(s: str) -> str:
    """Wrap an IRI string in angle brackets, percent-encoding any
    non-ASCII characters in the path/fragment.

    Virtuoso's SPARQL parser doesn't fully implement RFC 3987 IRIs —
    a raw Greek/Cyrillic/etc. character in the IRI body crashes the
    parser and the whole SPARQL UPDATE 500s. RFC 3986 says non-ASCII
    must be percent-encoded for safe interchange, so we do that here
    and let Virtuoso see plain ASCII. Round-trip is lossless: the IRI
    decodes back to the same Unicode string in any client that
    follows the RFC.

    The `safe` set covers every reserved + unreserved character that
    can legally appear unencoded in a URI, plus the percent itself so
    we don't double-encode an already-encoded IRI from upstream."""
    return f"<{_percent_encode_iri(s)}>"


def _lit(value, *, lang: str | None = None,
         datatype: str | None = None) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    # Virtuoso's SPARQL parser doesn't honour \" inside a "..."
    # literal — it terminates the string at the first \" and chokes
    # on whatever follows. Escape to the Unicode codepoint \u0022
    # instead; that's portable across all RFC-compliant SPARQL
    # implementations and Virtuoso's parser handles it cleanly.
    # Same logic for the other control chars: use the Turtle/SPARQL
    # \u escape syntax, not the C-style \n.
    s = (
        str(value)
        .replace("\\", "\\u005C")
        .replace('"', '\\u0022')
        .replace("\n", "\\u000A")
        .replace("\r", "\\u000D")
        .replace("\t", "\\u0009")
    )
    out = f'"{s}"'
    if lang:
        out += f"@{lang}"
    elif datatype:
        out += f"^^<{datatype}>"
    return out


def _decimal(value) -> str | None:
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f'"{f!r}"^^<{XSD_DECIMAL}>'


# ── renderers ────────────────────────────────────────────────────

# UpsertCompany keys rendered as a plain fontem: literal -> local name.
_COMPANY_LITERAL_FIELDS: tuple[tuple[str, str], ...] = (
    ("lei", "lei"), ("vat", "vat"), ("cik", "cik"),
    ("legal_form", "legalForm"), ("postal_code", "postalCode"),
    ("entity_kind", "entityKind"), ("registered_as", "registeredAs"),
    ("registered_at", "registeredAt"), ("jurisdiction", "jurisdiction"),
    ("registration_status", "registrationStatus"),
    ("entity_creation_date", "entityCreationDate"),
    ("address", "address"), ("city", "city"), ("region", "region"),
    ("hq_address", "hqAddress"), ("hq_city", "hqCity"),
    ("hq_region", "hqRegion"), ("hq_postal_code", "hqPostalCode"),
)

#: Every UpsertCompany key that renders a triple -> its predicate. The
#: renderer writes from it and the partial replace deletes from it.
COMPANY_FIELD_PREDICATES: dict[str, str] = {
    "name": RDFS_LABEL,
    **{key: f"{FONTEM}{local}" for key, local in _COMPANY_LITERAL_FIELDS},
    "country": WDT_P17,
    "hq_country": f"{FONTEM}hqCountry",
    "active": f"{FONTEM}active",
    "aliases": f"{FONTEM}alias",
}


def company_partial_predicates(event_type: str, payload: dict) -> tuple[str, ...] | None:
    """The predicates a partial UpsertCompany replaces, or None when the
    event describes the whole entity.

    Only load_gleif describes a whole company, and it always states
    entity_kind; the relabel cleanup depends on it refreshing the subject
    wholesale. Every other producer sends a slice -- {gmr_id, lei} from
    load_gleif_relationships, a notice's name and country from
    load_ted_contracts -- and a whole-subject replace with a slice deleted
    the GLEIF record it knew nothing about, while Neo4j merged the same
    event and kept it. A key is stated when its value is not null: the
    rule the Neo4j sink applies to its SET map.
    """
    if event_type != "UpsertCompany" or payload.get("entity_kind"):
        return None
    return tuple(pred for key, pred in COMPANY_FIELD_PREDICATES.items()
                 if payload.get(key) is not None)


def company_subject_label(p: dict) -> str:
    """Subject label from GLEIF entity_kind: FUND -> InvestmentFund,
    anything else (or absent) -> Company. Single source of truth shared
    with the sink's stale-subject cleanup."""
    return "InvestmentFund" if p.get("entity_kind") == "FUND" else "Company"


def render_upsert_company(p: dict) -> list[Triple]:  # pylint: disable=too-many-branches
    # entity_kind (GLEIF category) decides the subject + rdf:type; the
    # sink drops the opposite subject in the same update so replays and
    # relabels converge.
    label = company_subject_label(p)
    iri = f"http://data.fontem.eu/id/{label}/{p['gmr_id']}"
    out: list[Triple] = [
        Triple(iri, RDF_TYPE, _iri(f"{FONTEM}{label}"), is_literal=False),
    ]
    if name := _lit(p.get("name"), lang="en"):
        out.append(Triple(iri, RDFS_LABEL, name, is_literal=True))
    for key, pred in _COMPANY_LITERAL_FIELDS:
        if v := _lit(p.get(key)):
            out.append(Triple(iri, f"{FONTEM}{pred}", v, is_literal=True))
    if country := _lit(p.get("country")):
        out.append(Triple(iri, WDT_P17, country, is_literal=True))
    if hq_country := _lit(p.get("hq_country")):
        out.append(Triple(iri, f"{FONTEM}hqCountry", hq_country, is_literal=True))
    if (active := p.get("active")) is not None:
        out.append(Triple(iri, f"{FONTEM}active",
                          "true" if active else "false", is_literal=True))
    for alias in (p.get("aliases") or []):
        if a := _lit(alias):
            out.append(Triple(iri, f"{FONTEM}alias", a, is_literal=True))
    return out


def render_upsert_sanctioned_entity(p: dict) -> list[Triple]:
    iri = f"http://data.fontem.eu/id/Sanction/{p['entity_id']}"
    out: list[Triple] = [
        Triple(iri, RDF_TYPE, _iri(f"{FONTEM}SanctionedEntity")),
        Triple(iri, f"{FONTEM}euReference",
               _lit(p["eu_reference"]) or '""', is_literal=True),
    ]
    if name := _lit(p.get("name"), lang="en"):
        out.append(Triple(iri, RDFS_LABEL, name, is_literal=True))
    for alias in p.get("aliases") or ():
        if a := _lit(alias):
            out.append(Triple(iri, SKOS_ALT_LABEL, a, is_literal=True))
    if dt := (p.get("designation_date") or "").strip()[:10]:
        out.append(Triple(iri, f"{FONTEM}designationDate",
                          f'"{dt}"^^<{XSD_DATE}>', is_literal=True))
    if reg := _lit(p.get("sanction_regime")):
        out.append(Triple(iri, f"{FONTEM}sanctionRegime", reg, is_literal=True))
    if lb := _lit(p.get("legal_basis")):
        out.append(Triple(iri, f"{FONTEM}legalBasis", lb, is_literal=True))
    # person|entity; absent on pre-2026-07-14 events (all entities then)
    if st := _lit(p.get("subject_type")):
        out.append(Triple(iri, f"{FONTEM}subjectType", st, is_literal=True))
    if lr := _lit(p.get("listing_reason")):
        out.append(Triple(iri, f"{FONTEM}listingReason", lr, is_literal=True))
    return out


_FILING_FIELD_PROPS: dict[str, str] = {
    "revenue": f"{FONTEM}revenue",
    "gross_profit": f"{FONTEM}grossProfit",
    "operating_income": f"{FONTEM}operatingIncome",
    "net_income": f"{FONTEM}netIncome",
    "eps": f"{FONTEM}eps",
    "total_assets": f"{FONTEM}totalAssets",
    "total_liabilities": f"{FONTEM}totalLiabilities",
    "equity": f"{FONTEM}equity",
    "cash_and_equivalents": f"{FONTEM}cash",
    "cash": f"{FONTEM}cash",
    "capex": f"{FONTEM}capex",
    "operating_cashflow": f"{FONTEM}operatingCashflow",
    "free_cashflow": f"{FONTEM}freeCashflow",
    "current_assets": f"{FONTEM}currentAssets",
    "current_liabilities": f"{FONTEM}currentLiabilities",
    "shares_outstanding": f"{FONTEM}sharesOutstanding",
    "long_term_debt": f"{FONTEM}longTermDebt",
    "interest_expense": f"{FONTEM}interestExpense",
    "income_tax_expense": f"{FONTEM}incomeTaxExpense",
    "depreciation_amortization": f"{FONTEM}depreciationAmortization",
    "inventory": f"{FONTEM}inventory",
}


def render_upsert_filing(p: dict) -> list[Triple]:
    seed = f"filing:{p['gmr_id']}:{p['year']}:{p['source']}"
    fid = uuid.uuid5(uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8"), seed)
    iri = f"http://data.fontem.eu/id/Filing/{fid}"
    company_iri = f"http://data.fontem.eu/id/Company/{p['gmr_id']}"
    out: list[Triple] = [
        Triple(iri, RDF_TYPE, _iri(f"{FONTEM}Filing")),
        Triple(iri, f"{FONTEM}filedBy", _iri(company_iri)),
        Triple(iri, f"{FONTEM}fiscalYear",
               f'"{int(p["year"])}"^^<{XSD_GYEAR}>', is_literal=True),
        Triple(iri, f"{FONTEM}filingSource",
               _lit(p["source"]) or '""', is_literal=True),
    ]
    if fd := (p.get("filing_date") or "").strip()[:10]:
        out.append(Triple(iri, f"{FONTEM}filingDate",
                          f'"{fd}"^^<{XSD_DATE}>', is_literal=True))
    for key, prop in _FILING_FIELD_PROPS.items():
        v = _decimal(p.get(key))
        if v is not None:
            out.append(Triple(iri, prop, v, is_literal=True))
    return out


def render_assert_same_as(p: dict) -> list[Triple]:
    return [
        Triple(p["a_iri"], OWL_SAME_AS, _iri(p["b_iri"])),
    ]


def render_retract_same_as(p: dict) -> list[Triple]:
    """Triples to DELETE, not insert — see RETRACTION_EVENTS.

    Both directions are emitted. owl:sameAs is symmetric, and which
    direction was originally written depends on which side the
    consolidator happened to treat as the source; a retraction that
    removed only one of them would leave the equivalence standing.
    """
    return [
        Triple(p["a_iri"], OWL_SAME_AS, _iri(p["b_iri"])),
        Triple(p["b_iri"], OWL_SAME_AS, _iri(p["a_iri"])),
    ]


# ── generic-schema renderers ─────────────────────────────────────


def render_upsert_taxonomy_code(p: dict) -> list[Triple]:
    """TaxonomyCode IRI is per-system: id/{System}/{code}.
    Label-cased system name keeps IRIs human-readable (CPV, NUTS, …)."""
    sys_camel = p["system"].replace("-", "_").title().replace("_", "")
    iri = f"http://data.fontem.eu/id/{sys_camel}/{p['code']}"
    out: list[Triple] = [
        Triple(iri, RDF_TYPE, _iri(f"{FONTEM}TaxonomyCode")),
        Triple(iri, RDF_TYPE, _iri(f"{FONTEM}{sys_camel}")),
        Triple(iri, f"{FONTEM}taxonomySystem",
               _lit(p["system"]) or '""', is_literal=True),
        Triple(iri, f"{FONTEM}code",
               _lit(p["code"]) or '""', is_literal=True),
    ]
    if label := _lit(p.get("label"), lang=p.get("label_lang")):
        out.append(Triple(iri, RDFS_LABEL, label, is_literal=True))
    if (parent := p.get("parent_code")):
        parent_iri = f"http://data.fontem.eu/id/{sys_camel}/{parent}"
        # SKOS broader → hierarchical parent.
        out.append(Triple(
            iri, "http://www.w3.org/2004/02/skos/core#broader",
            _iri(parent_iri),
        ))
    if (lvl := p.get("level")) is not None:
        out.append(Triple(iri, f"{FONTEM}level",
                          str(int(lvl)), is_literal=True))
    if desc := _lit(p.get("description")):
        out.append(Triple(iri, f"{FONTEM}description", desc, is_literal=True))
    return out


_CONTRACT_ENTITY = "http://data.fontem.eu/id/ContractEntity/"


def _entity_iri(iri: str) -> str:
    """``.../id/ContractEntity/<contract_key>`` is how a relationship event
    tells the Neo4j sink to key a contract by contract_key; in this store
    the contract entity's subject is ``.../id/Contract/<contract_key>``
    (the register and contract-entity renderers above), so an edge must
    land on that subject or it joins nothing."""
    if iri.startswith(_CONTRACT_ENTITY):
        return "http://data.fontem.eu/id/Contract/" + iri[len(_CONTRACT_ENTITY):]
    return iri


def render_upsert_relationship(p: dict) -> list[Triple]:
    """A typed edge between two existing IRIs. Predicate is either
    a full IRI or a fontem-shorthand resolved against the FONTEM
    namespace."""
    pred = p["predicate"]
    if not pred.startswith("http"):
        pred = f"{FONTEM}{pred}"
    out: list[Triple] = [
        Triple(_entity_iri(p["src_iri"]), pred, _iri(_entity_iri(p["dst_iri"]))),
    ]
    # valid_from / valid_to are surfaced as reified edge metadata
    # via fontem:hasRelationshipMeta — kept off the bare triple so
    # OWL2-RL / SHACL queries stay simple. Skipped here because the
    # producer hasn't asked for time-windowing yet; revisit when
    # gleif_relationships starts caring about expirations.
    return out


def render_upsert_disclosure(p: dict) -> list[Triple]:
    """Disclosure IRI is per-system: id/{System}Disclosure/{disclosure_id}.
    company_gmr_id is optional — when absent (e.g. EU lobbying register
    where the registrant is the Lobbyist itself), the fontem:filedBy
    edge is skipped and the registrant identity rides in details.
    """
    sys_camel = p["system"].replace("-", "_").title().replace("_", "")
    iri = f"http://data.fontem.eu/id/{sys_camel}Disclosure/{p['disclosure_id']}"
    out: list[Triple] = [
        Triple(iri, RDF_TYPE, _iri(f"{FONTEM}Disclosure")),
        Triple(iri, RDF_TYPE, _iri(f"{FONTEM}{sys_camel}Disclosure")),
        Triple(iri, f"{FONTEM}disclosureSystem",
               _lit(p["system"]) or '""', is_literal=True),
        Triple(iri, f"{FONTEM}disclosureId",
               _lit(p["disclosure_id"]) or '""', is_literal=True),
    ]
    if cid := p.get("company_gmr_id"):
        company_iri = f"http://data.fontem.eu/id/Company/{cid}"
        out.append(Triple(iri, f"{FONTEM}filedBy", _iri(company_iri)))
    if dt := _lit(p.get("disclosure_type")):
        out.append(Triple(iri, f"{FONTEM}disclosureType", dt, is_literal=True))
    if fd := (p.get("filed_date") or "").strip()[:10]:
        out.append(Triple(iri, f"{FONTEM}filedDate",
                          f'"{fd}"^^<{XSD_DATE}>', is_literal=True))
    if (yr := p.get("year")) is not None:
        out.append(Triple(iri, f"{FONTEM}year",
                          f'"{int(yr)}"^^<{XSD_GYEAR}>', is_literal=True))
    if title := _lit(p.get("title"), lang="en"):
        out.append(Triple(iri, RDFS_LABEL, title, is_literal=True))
    if url := _lit(p.get("url")):
        out.append(Triple(iri, f"{FONTEM}url", url, is_literal=True))
    # `details` carries system-specific keys — we flatten one level
    # under fontem:detail{Key} so SPARQL can filter without parsing
    # JSON literals. Two-level nesting would need a richer mapping;
    # producers keep `details` flat by convention.
    for k, v in (p.get("details") or {}).items():
        if v is None:
            continue
        if isinstance(v, (int, float)):
            lit = _decimal(v)
            if lit is None:
                continue
            out.append(Triple(
                iri, f"{FONTEM}detail_{k}", lit, is_literal=True,
            ))
        elif isinstance(v, str):
            # Must escape via _lit — Virtuoso's SPARQL parser closes
            # the literal on the first un-escaped quote and 400s on
            # the rest. Real example: eu-cohesion description with
            # an embedded "multi-hazard flooding" jammed virtuoso_sink
            # at seq 4,806,634 from 2026-06-09 until this fix.
            if lit := _lit(v):
                out.append(Triple(
                    iri, f"{FONTEM}detail_{k}", lit, is_literal=True,
                ))
    return out


def render_upsert_exchange_rate(p: dict) -> list[Triple]:
    """ExchangeRate IRI is per-(base, target, date) — easy to dedup,
    easy to query."""
    iri = (
        f"http://data.fontem.eu/id/ExchangeRate/"
        f"{p['base']}-{p['target']}-{p['date']}"
    )
    out: list[Triple] = [
        Triple(iri, RDF_TYPE, _iri(f"{FONTEM}ExchangeRate")),
        Triple(iri, f"{FONTEM}base",
               _lit(p["base"]) or '""', is_literal=True),
        Triple(iri, f"{FONTEM}target",
               _lit(p["target"]) or '""', is_literal=True),
        Triple(iri, f"{FONTEM}date",
               f'"{p["date"]}"^^<{XSD_DATE}>', is_literal=True),
        Triple(iri, f"{FONTEM}rate",
               _decimal(p["rate"]) or '"0"', is_literal=True),
    ]
    if src := _lit(p.get("source")):
        out.append(Triple(iri, f"{FONTEM}rateSource", src, is_literal=True))
    return out


def render_upsert_investment_fund(p: dict) -> list[Triple]:
    """Pooled investment vehicle — a first-class entity, distinct from
    fontem:Company. Same gmr_id namespace as companies; the sink layer
    drops the entity's pre-fund .../id/Company/<gmr_id> subject in the
    same SPARQL update (see _sparql_update) so replays converge."""
    iri = f"http://data.fontem.eu/id/InvestmentFund/{p['gmr_id']}"
    out: list[Triple] = [
        Triple(iri, RDF_TYPE, _iri(f"{FONTEM}InvestmentFund"),
               is_literal=False),
    ]
    if name := _lit(p.get("name"), lang="en"):
        out.append(Triple(iri, RDFS_LABEL, name, is_literal=True))
    if lei := _lit(p.get("lei")):
        out.append(Triple(iri, f"{FONTEM}lei", lei, is_literal=True))
    if country := _lit(p.get("country")):
        out.append(Triple(iri, WDT_P17, country, is_literal=True))
    if (active := p.get("active")) is not None:
        out.append(Triple(iri, f"{FONTEM}active",
                          "true" if active else "false", is_literal=True))
    if lf := _lit(p.get("legal_form")):
        out.append(Triple(iri, f"{FONTEM}legalForm", lf, is_literal=True))
    if ft := _lit(p.get("fund_type")):
        out.append(Triple(iri, f"{FONTEM}fundType", ft, is_literal=True))
    return out


def render_upsert_listing(p: dict) -> list[Triple]:
    iri = f"http://data.fontem.eu/id/Listing/{p['ticker']}"
    # Fund units belong to an InvestmentFund entity, company equity to
    # a Company — same gmr_id either way; the granular security_type
    # decides which subject the listingOf edge points at.
    owner = ("InvestmentFund"
             if is_fund_security_type(p.get("security_type"))
             else "Company")
    company_iri = f"http://data.fontem.eu/id/{owner}/{p['company_gmr_id']}"
    out: list[Triple] = [
        Triple(iri, RDF_TYPE, _iri(f"{FONTEM}Listing")),
        # The Listing → owner linkage. Using fontem:listingOf so the
        # inverse fontem:hasListing falls out via OWL2-RL closure.
        Triple(iri, f"{FONTEM}listingOf", _iri(company_iri)),
        Triple(iri, f"{FONTEM}ticker",
               _lit(p["ticker"]) or '""', is_literal=True),
    ]
    if exch := _lit(p.get("exchange")):
        out.append(Triple(iri, f"{FONTEM}exchange", exch, is_literal=True))
    if cur := _lit(p.get("currency")):
        out.append(Triple(iri, f"{FONTEM}currency", cur, is_literal=True))
    if (active := p.get("active")) is not None:
        out.append(Triple(iri, f"{FONTEM}active",
                          "true" if active else "false", is_literal=True))
    if isin := _lit(p.get("isin")):
        out.append(Triple(iri, f"{FONTEM}isin", isin, is_literal=True))
    if mic := _lit(p.get("mic")):
        out.append(Triple(iri, f"{FONTEM}mic", mic, is_literal=True))
    if st := _lit(p.get("security_type")):
        out.append(Triple(iri, f"{FONTEM}securityType", st,
                          is_literal=True))
    return out


def render_upsert_authority(p: dict) -> list[Triple]:
    iri = f"http://data.fontem.eu/id/Authority/{p['authority_id']}"
    out: list[Triple] = [
        Triple(iri, RDF_TYPE, _iri(f"{FONTEM}Authority")),
    ]
    if name := _lit(p.get("name"), lang="en"):
        out.append(Triple(iri, RDFS_LABEL, name, is_literal=True))
    if country := _lit(p.get("country")):
        out.append(Triple(iri, WDT_P17, country, is_literal=True))
    if at := _lit(p.get("authority_type")):
        out.append(Triple(iri, f"{FONTEM}authorityType", at, is_literal=True))
    if nid := _lit(p.get("national_id")):
        out.append(Triple(iri, f"{FONTEM}nationalId", nid, is_literal=True))
    if url := _lit(p.get("url")):
        out.append(Triple(iri, f"{FONTEM}url", url, is_literal=True))
    if pc := _lit(p.get("postal_code")):
        out.append(Triple(iri, f"{FONTEM}postalCode", pc, is_literal=True))
    if city := _lit(p.get("city")):
        out.append(Triple(iri, f"{FONTEM}city", city, is_literal=True))
    if nuts := _lit(p.get("nuts")):
        out.append(Triple(iri, f"{FONTEM}nuts", nuts, is_literal=True))
    return out


def render_translate_authority_name(p: dict) -> list[Triple]:
    """TranslateAuthorityName -> language-tagged skos:altLabel triples on
    the Authority subject, one per translation.

    This is an ADDITIVE enrichment: the sink applies it as a scoped
    replace (see SCOPED_REPLACE_PREDICATES) that only touches
    skos:altLabel, so the authority's identity/name/country triples
    survive. The Authority renderer never emits skos:altLabel, so the
    scoped delete is safe — it clears only prior translations.
    """
    iri = f"http://data.fontem.eu/id/Authority/{p['authority_id']}"
    out: list[Triple] = []
    for lang, value in (p.get("translations") or {}).items():
        if label := _lit(value, lang=lang):
            out.append(Triple(iri, SKOS_ALT_LABEL, label, is_literal=True))
    return out


def _publication_number_triples(iri: str, p: dict) -> list[Triple]:
    """The human-readable TED id ("295342-2026").

    Without it a reader has to call the runtime lookup endpoint to build
    a TED link — a per-row round trip on a page that lists 50 contracts.
    Shared by both grains so neither can drift.
    """
    if pubnum := _lit(p.get("ted_publication_number")):
        return [Triple(iri, f"{FONTEM}tedPublicationNumber", pubnum,
                       is_literal=True)]
    return []


def _contract_value_triples(iri: str, p: dict) -> list[Triple]:
    """Monetary-value triples (eur / currency / original / quality),
    split out of render_upsert_contract to keep its cognitive complexity
    in check. Shared by both grains, so a field added here reaches the
    legacy Contract subject and the Notice subject alike.

    The quality fields are not decoration. A reader seeing valueEur with
    no valueLowConfidence and no valueQualityFlag cannot tell a
    trustworthy figure from an `implausible_magnitude` one, and will sum
    them together — which is exactly what the Neo4j read path guards
    against with trusted_value_sum. Projecting the value without its
    caveat is worse than projecting neither.
    """
    out: list[Triple] = []
    if (v_eur := p.get("value_eur")) is not None:
        v = _decimal(v_eur)
        if v is not None:
            out.append(Triple(iri, f"{FONTEM}valueEur", v, is_literal=True))
    if cur := _lit(p.get("value_currency")):
        out.append(Triple(iri, f"{FONTEM}valueCurrency", cur, is_literal=True))
    if (v_orig := p.get("value_original")) is not None:
        v = _decimal(v_orig)
        if v is not None:
            out.append(Triple(iri, f"{FONTEM}valueOriginal", v, is_literal=True))
    # Pre-modification totals (legacy F20 self-contains before+after); the
    # before->after delta is the value-change corruption signal.
    if (v_before := p.get("value_before_eur")) is not None:
        v = _decimal(v_before)
        if v is not None:
            out.append(
                Triple(iri, f"{FONTEM}valueBeforeEur", v, is_literal=True)
            )
    if (v_before_orig := p.get("value_before_original")) is not None:
        v = _decimal(v_before_orig)
        if v is not None:
            out.append(
                Triple(iri, f"{FONTEM}valueBeforeOriginal", v, is_literal=True)
            )
    out.extend(_contract_value_quality_triples(iri, p))
    return out


def _contract_value_quality_triples(iri: str, p: dict) -> list[Triple]:
    """How much to trust the monetary value.

    Booleans are emitted only when TRUE: absent means "not flagged", and
    a `false` triple on 750k contracts is 750k triples saying nothing.
    """
    out: list[Triple] = []
    if p.get("value_low_confidence"):
        out.append(Triple(iri, f"{FONTEM}valueLowConfidence",
                          f'"true"^^<{XSD_BOOLEAN}>', is_literal=True))
    if p.get("value_payable_discrepancy"):
        out.append(Triple(iri, f"{FONTEM}valuePayableDiscrepancy",
                          f'"true"^^<{XSD_BOOLEAN}>', is_literal=True))
    # "ok" is the overwhelmingly common value and tells a reader nothing
    # actionable; the seven other flags are the ones worth carrying.
    flag = _lit(p.get("value_quality_flag"))
    if flag and flag != '"ok"':
        out.append(Triple(iri, f"{FONTEM}valueQualityFlag", flag,
                          is_literal=True))
    if (conf := p.get("value_confidence")) is not None:
        v = _decimal(conf)
        if v is not None:
            out.append(Triple(iri, f"{FONTEM}valueConfidence", v,
                              is_literal=True))
    if (est := p.get("estimated_value_eur")) is not None:
        v = _decimal(est)
        if v is not None:
            out.append(Triple(iri, f"{FONTEM}estimatedValueEur", v,
                              is_literal=True))
    return out


# Keys a collapse_modifications value-rollup UpsertContract carries.
#
# A rollup is a PARTIAL: it restates current_value / is_current on a notice
# that a full event already rendered. This sink otherwise upserts by full
# per-subject wipe+replace (DELETE <iri> ?p ?o ; INSERT ...), so rendering a
# partial under those semantics would delete the subject's real triples and
# re-insert only the two rollup fields. It is safe now because the sink scopes
# the replace to exactly the rollup predicates -- see rollup_scoped_predicates
# and the payload-aware branch in sink._delete_clause.
#
# The subject is the OTHER half of getting this right. A rollup carries
# contract_key, which used to route it through contract_notice_subject() to
# .../Notice/<ted_notice_id> -- but no full event in the log carries
# contract_key (all 844,029 are pre-native), so every notice's real triples
# live at .../Contract/<ted_notice_id>. The rollup therefore landed on a
# subject of its own: 27,142 orphan Notice subjects holding a lone
# fontem:isCurrent, invisible to a read path that looks for isCurrent on the
# contract subject. contract_notice_subject() now returns None for a rollup so
# it falls back to ev.iri, which is that real subject.
_ROLLUP_ONLY_KEYS = {"ted_notice_id", "current_value", "is_current", "contract_key"}


CURRENT_VALUE = f"{FONTEM}currentValue"
IS_CURRENT = f"{FONTEM}isCurrent"


def is_rollup_only(p: dict) -> bool:
    """True for a value-collapse partial: it carries the rollup fields
    and nothing else. `{"ted_notice_id"}` alone is not a rollup — it is a
    degenerate full event and still means whole-subject replace."""
    return set(p).issubset(_ROLLUP_ONLY_KEYS) and p.keys() != {"ted_notice_id"}


def rollup_scoped_predicates(event_type: str, payload: dict) -> tuple[str, ...] | None:
    """Predicates a rollup partial replaces, or None if not a rollup.

    Separate from SCOPED_REPLACE_PREDICATES because that map keys on
    event type alone, and a rollup arrives as an UpsertContract exactly
    like a full one — the difference is in the payload.
    """
    if event_type == "UpsertContract" and is_rollup_only(payload):
        return (CURRENT_VALUE, IS_CURRENT)
    return None


def _render_contract_rollup(p: dict) -> list[Triple]:
    """The collapse pass's verdict for one notice: the contract's current
    value, and whether this notice is the canonical one for it.

    Without these a reader must fall back to `notice_type != 'can-modif'`
    and the raw value_eur — which does not double-count, but does miss
    the collapsed figure for every modified contract.
    """
    subject = contract_notice_subject(p) or (
        f"http://data.fontem.eu/id/Contract/{p['ted_notice_id']}"
    )
    out: list[Triple] = []
    if (cv := p.get("current_value")) is not None:
        v = _decimal(cv)
        if v is not None:
            out.append(Triple(subject, CURRENT_VALUE, v, is_literal=True))
    if (cur := p.get("is_current")) is not None:
        out.append(Triple(subject, IS_CURRENT,
                          f'"{str(bool(cur)).lower()}"^^<{XSD_BOOLEAN}>',
                          is_literal=True))
    return out


def contract_notice_subject(p: dict) -> str | None:
    """The wipe-and-replace subject for a notice-grain (contract_key)
    UpsertContract: the Notice subject, keyed by ted_notice_id. Returns
    None for legacy notice-id-keyed contract events, which keep ev.iri.
    Single source of truth shared with the sink's replace-subject
    override (mirrors company_subject_label).

    A value rollup is NOT a notice-grain event, even though it carries
    contract_key. It restates two fields on a notice that some earlier
    event already rendered, and that event decided the subject. Routing
    the rollup here keyed on contract_key alone sent it to
    .../Notice/<id> while every full event in the log (all 844,029 of
    them are pre-native and carry no contract_key) had rendered the
    notice at .../Contract/<id>. The result was 27,142 orphan Notice
    subjects holding a lone fontem:isCurrent, and a read path that
    never saw isCurrent at all — so `_CANONICAL` fell through to
    `notice_type != 'can-modif'` and hid every contract whose only
    notice is a modification. Returning None hands the rollup back to
    ev.iri, which is already the notice's real subject."""
    if is_rollup_only(p):
        return None
    if p.get("contract_key") and p.get("ted_notice_id"):
        return f"http://data.fontem.eu/id/Notice/{p['ted_notice_id']}"
    return None


def _contract_party_triples(iri: str, p: dict) -> list[Triple]:
    """parties[] → per-role Company edges on the NOTICE subject.
    Deliberately flat: fontem:winner / fontem:namedTenderer only. Rank /
    consortium structure would need blank-node reification, and blank
    nodes under per-subject wipe-and-replace become orphan garbage (the
    DELETE only matches the named subject), so we don't emit them."""
    role_preds = {"winner": f"{FONTEM}winner",
                  "named_tenderer": f"{FONTEM}namedTenderer"}
    out: list[Triple] = []
    for party in p.get("parties") or ():
        pred = role_preds.get(party.get("role"))
        cid = party.get("company_gmr_id")
        if pred and cid:
            c_iri = f"http://data.fontem.eu/id/Company/{cid}"
            out.append(Triple(iri, pred, _iri(c_iri)))
    return out


def _render_contract_notice_grain(p: dict) -> list[Triple]:
    """Notice-grain rendering for the new Contract/Notice event shape.

    One event == one notice, so the event's wipe-and-replace identity is
    the NOTICE subject (.../Notice/<ted_notice_id>): it carries every
    per-notice literal and edge. The underlying contract aggregates MANY
    notices and therefore CANNOT be built incrementally under
    wipe-and-replace — each arriving notice would wipe the other
    notices' contributions. The .../Contract/<contract_key> subject is a
    node reference from the notice side (fontem:noticeOf) plus a minimal
    monotone identity set (rdf:type + fontem:contractKey) that the sink
    only ever INSERTs, never DELETEs — idempotent because identical
    triples are set-semantics in RDF. Mutable per-contract aggregates
    (current value etc.) intentionally stay OFF the Contract subject;
    consumers aggregate by traversing noticeOf in SPARQL."""
    notice_iri = contract_notice_subject(p)
    contract_iri = f"http://data.fontem.eu/id/Contract/{p['contract_key']}"
    out: list[Triple] = [
        Triple(notice_iri, RDF_TYPE, _iri(f"{FONTEM}Notice")),
        Triple(notice_iri, f"{FONTEM}tedNoticeId",
               _lit(p["ted_notice_id"]) or '""', is_literal=True),
        Triple(notice_iri, f"{FONTEM}noticeOf", _iri(contract_iri)),
    ]
    if nk := _lit(p.get("notice_kind")):
        out.append(Triple(notice_iri, f"{FONTEM}noticeKind", nk,
                          is_literal=True))
    if title := _lit(p.get("title"), lang="en"):
        out.append(Triple(notice_iri, RDFS_LABEL, title, is_literal=True))
    if aid := p.get("authority_id"):
        a_iri = f"http://data.fontem.eu/id/Authority/{aid}"
        out.append(Triple(notice_iri, f"{FONTEM}awardedBy", _iri(a_iri)))
    if cid := p.get("company_gmr_id"):
        c_iri = f"http://data.fontem.eu/id/Company/{cid}"
        out.append(Triple(notice_iri, f"{FONTEM}awardedTo", _iri(c_iri)))
    out.extend(_contract_party_triples(notice_iri, p))
    out.extend(_publication_number_triples(notice_iri, p))
    if pd := (p.get("publication_date") or "").strip()[:10]:
        out.append(Triple(notice_iri, f"{FONTEM}publicationDate",
                          f'"{pd}"^^<{XSD_DATE}>', is_literal=True))
    out.extend(_contract_value_triples(notice_iri, p))
    if p.get("value_quarantined"):
        out.append(Triple(notice_iri, f"{FONTEM}valueQuarantined", "true",
                          is_literal=True))
        if reason := _lit(p.get("value_quarantine_reason")):
            out.append(Triple(notice_iri, f"{FONTEM}valueQuarantineReason",
                              reason, is_literal=True))
    for key, pred in (("cpv", "cpv"), ("nuts", "nuts"),
                      ("language", "language")):
        if v := _lit(p.get(key)):
            out.append(Triple(notice_iri, f"{FONTEM}{pred}", v,
                              is_literal=True))
    out.extend(_contract_integrity_triples(notice_iri, p))
    # Monotone Contract-identity triples — the ONLY triples this sink
    # ever emits at the Contract subject. They ride in the same INSERT
    # DATA as the notice triples but are outside the DELETE's scope
    # (the sink's wipe targets the Notice subject only).
    out.append(Triple(contract_iri, RDF_TYPE, _iri(f"{FONTEM}Contract")))
    out.append(Triple(contract_iri, f"{FONTEM}contractKey",
                      _lit(p["contract_key"]) or '""', is_literal=True))
    return out


_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
# Register fields (UpsertContract.source, e.g. "base-pt": Portugal's BASE)
# projected as literals: predicate local name, payload key, XSD datatype.
_REGISTER_LITERALS: tuple[tuple[str, str, str | None], ...] = (
    ("source", "source", None), ("sourceId", "source_id", None),
    ("sourceProcedureId", "source_procedure_id", None),
    ("signedDate", "signed_date", XSD_DATE), ("decisionDate", "decision_date", XSD_DATE),
    ("publicationDate", "publication_date", XSD_DATE),
    ("contractType", "contract_type", None), ("procedureType", "procedure_type", None),
    ("cpv", "cpv", None), ("nuts", "nuts", None),
)


def _register_literal_triples(iri: str, p: dict) -> list[Triple]:
    """The register fields as literals; a malformed date is left out,
    never sent as xsd:date."""
    out: list[Triple] = []
    for pred, key, xsd in _REGISTER_LITERALS:
        raw = str(p.get(key) or "").strip()
        if xsd and not _ISO_DATE.fullmatch(raw[:10]):
            continue
        lit = _lit(raw[:10], datatype=xsd) if xsd else _lit(raw)
        if lit:
            out.append(Triple(iri, f"{FONTEM}{pred}", lit, is_literal=True))
    return out


def _render_register_contract(p: dict) -> list[Triple]:
    """A contract from a national register (``source`` set, e.g. "base-pt").

    It has no TED notice: its subject is the contract itself,
    .../Contract/<contract_key> ("base-pt:<idcontrato>"), which is also the
    event's IRI, so the sink's wipe-and-replace covers exactly this
    record. The winners come from parties[] (awardedTo), the buyer from
    authority_id (awardedBy); value triples as for a TED contract."""
    iri = f"http://data.fontem.eu/id/Contract/{p['contract_key']}"
    out: list[Triple] = [Triple(iri, RDF_TYPE, _iri(f"{FONTEM}Contract"))]
    if title := _lit(p.get("title"), lang=p.get("title_lang") or None):
        out.append(Triple(iri, RDFS_LABEL, title, is_literal=True))
    if aid := p.get("authority_id"):
        out.append(Triple(iri, f"{FONTEM}awardedBy",
                          _iri(f"http://data.fontem.eu/id/Authority/{aid}")))
    for party in p.get("parties") or []:
        if party.get("role") == "winner":
            out.append(Triple(iri, f"{FONTEM}awardedTo", _iri(
                f"http://data.fontem.eu/id/Company/{party['company_gmr_id']}")))
    out.extend(_register_literal_triples(iri, p))
    out.extend(_contract_value_triples(iri, p))
    out.extend(_contract_integrity_triples(iri, p))
    return out


def render_upsert_contract(p: dict) -> list[Triple]:  # pylint: disable=too-many-locals
    # The contract has ~15 schema-defined optional fields (value,
    # currency, dates, authority/company IRIs, CPV, NUTS, lot info)
    # that map 1:1 to local vars used to conditionally emit triples.
    # Splitting just shuffles the same locals across helpers.
    if p.get("source") not in (None, "ted"):
        return _render_register_contract(p)
    if is_rollup_only(p):
        # Value-collapse partial. Rendered, not dropped: current_value and
        # is_current are what let a reader sum a modified contract once
        # instead of once per restatement, and Neo4j has had them all
        # along while this store did not.
        #
        # Safe now because the sink scopes the replace to exactly these
        # predicates (see rollup_scoped_predicates). It was NOT safe
        # before: this sink upserts by whole-subject wipe, so rendering a
        # partial would have deleted the subject's real triples and
        # re-inserted only the rollup.
        return _render_contract_rollup(p)
    if contract_notice_subject(p):
        # New Contract/Notice grain: contract_key present → render at the
        # Notice subject. Events without contract_key (the entire log
        # before the collapse_modifications regrain) keep the legacy
        # Contract/<ted_notice_id> rendering below, byte-for-byte, so a
        # replay from seq 0 is stable.
        return _render_contract_notice_grain(p)
    iri = f"http://data.fontem.eu/id/Contract/{p['ted_notice_id']}"
    out: list[Triple] = [
        Triple(iri, RDF_TYPE, _iri(f"{FONTEM}Contract")),
        Triple(iri, f"{FONTEM}tedNoticeId",
               _lit(p["ted_notice_id"]) or '""', is_literal=True),
    ]
    if title := _lit(p.get("title"), lang="en"):
        out.append(Triple(iri, RDFS_LABEL, title, is_literal=True))
    if aid := p.get("authority_id"):
        a_iri = f"http://data.fontem.eu/id/Authority/{aid}"
        out.append(Triple(iri, f"{FONTEM}awardedBy", _iri(a_iri)))
    if cid := p.get("company_gmr_id"):
        c_iri = f"http://data.fontem.eu/id/Company/{cid}"
        out.append(Triple(iri, f"{FONTEM}awardedTo", _iri(c_iri)))
    out.extend(_publication_number_triples(iri, p))
    if pd := (p.get("publication_date") or "").strip()[:10]:
        out.append(Triple(iri, f"{FONTEM}publicationDate",
                          f'"{pd}"^^<{XSD_DATE}>', is_literal=True))
    out.extend(_contract_value_triples(iri, p))
    # Value quarantine: when the platform withheld the monetary fields
    # (bad published data), say so — the subject-replace upsert already
    # dropped the old value triples because the event omits them.
    if p.get("value_quarantined"):
        out.append(Triple(iri, f"{FONTEM}valueQuarantined", "true",
                          is_literal=True))
        if reason := _lit(p.get("value_quarantine_reason")):
            out.append(Triple(iri, f"{FONTEM}valueQuarantineReason",
                              reason, is_literal=True))
    if cpv := _lit(p.get("cpv")):
        out.append(Triple(iri, f"{FONTEM}cpv", cpv, is_literal=True))
    if nuts := _lit(p.get("nuts")):
        out.append(Triple(iri, f"{FONTEM}nuts", nuts, is_literal=True))
    if lang := _lit(p.get("language")):
        out.append(Triple(iri, f"{FONTEM}language", lang, is_literal=True))
    out.extend(_contract_integrity_triples(iri, p))
    return out


_INTEGRITY_FLAGS = (
    ("is_framework", "isFramework"), ("eu_funded", "euFunded"),
    ("is_single_bidder", "isSingleBidder"), ("is_non_open", "isNonOpen"),
    ("is_no_call", "isNoCall"), ("is_price_only", "isPriceOnly"),
)


def _notice_identity_triples(iri: str, p: dict) -> list[Triple]:
    """Identity stamps a notice carries from its own XML (2026-09, single
    ingest path): the notice version, the pre-eForms file reference and
    the modification back-link in its notice-id form.

    The notice-id form also becomes a ``fontem:modifies`` edge: Notice
    subjects are keyed by ``ted_notice_id``, so the previous notice's IRI
    is derivable without a lookup. The publication-number form stays a
    literal (``fontem:modifiesPublicationNumber``, rendered with the
    integrity fields) — an eForms notice's IRI is its UUID, not its
    publication number, so SPARQL joins that form on
    ``fontem:tedPublicationNumber``."""
    out: list[Triple] = []
    if ver := _lit(p.get("notice_version")):
        out.append(Triple(iri, f"{FONTEM}noticeVersion", ver, is_literal=True))
    if lpid := _lit(p.get("legacy_procedure_id")):
        out.append(Triple(iri, f"{FONTEM}legacyProcedureId", lpid,
                          is_literal=True))
    if mni := _lit(p.get("modifies_notice_id")):
        out.append(Triple(iri, f"{FONTEM}modifiesNoticeId", mni, is_literal=True))
        out.append(Triple(
            iri, f"{FONTEM}modifies",
            _iri(f"http://data.fontem.eu/id/Notice/{p['modifies_notice_id']}"),
        ))
    return out


def _contract_integrity_triples(iri: str, p: dict) -> list[Triple]:  # pylint: disable=too-many-locals
    """Tender-integrity fields + the shared keystone's red flags, so SPARQL
    carries the same single-bidder / CRI signals as Neo4j. Split out of
    render_upsert_contract to keep that function's branch count in check."""
    out: list[Triple] = []
    if proc := _lit(p.get("procedure_type")):
        out.append(Triple(iri, f"{FONTEM}procedureType", proc, is_literal=True))
    if (tr := p.get("tenders_received")) is not None:
        out.append(Triple(iri, f"{FONTEM}tendersReceived",
                          f'"{int(tr)}"^^<{XSD_INTEGER}>', is_literal=True))
    if crit := _lit(p.get("award_criterion_type")):
        out.append(Triple(iri, f"{FONTEM}awardCriterionType", crit, is_literal=True))
    if dl := (p.get("submission_deadline") or "").strip()[:10]:
        out.append(Triple(iri, f"{FONTEM}submissionDeadline",
                          f'"{dl}"^^<{XSD_DATE}>', is_literal=True))
    if fp := _lit(p.get("funding_programme")):
        out.append(Triple(iri, f"{FONTEM}fundingProgramme", fp, is_literal=True))
    # eForms procedure id + notice type, and (on modifications) the original
    # award's publication-number — the join keys the MODIFIES linking pass uses.
    if proc_id := _lit(p.get("procedure_id")):
        out.append(Triple(iri, f"{FONTEM}procedureId", proc_id, is_literal=True))
    if nt := _lit(p.get("notice_type")):
        out.append(Triple(iri, f"{FONTEM}noticeType", nt, is_literal=True))
    if mpn := _lit(p.get("modifies_publication_number")):
        out.append(Triple(iri, f"{FONTEM}modifiesPublicationNumber", mpn,
                          is_literal=True))
    out.extend(_notice_identity_triples(iri, p))
    flags = dict(contract_red_flags(p))
    for fld, pred in _INTEGRITY_FLAGS:
        b = p.get(fld) if fld in ("is_framework", "eu_funded") else flags.get(fld)
        if b is not None:
            out.append(Triple(iri, f"{FONTEM}{pred}",
                              f'"{str(bool(b)).lower()}"^^<{XSD_BOOLEAN}>', is_literal=True))
    if (rf := flags.get("integrity_red_flags")) is not None:
        out.append(Triple(iri, f"{FONTEM}integrityRedFlags",
                          f'"{int(rf)}"^^<{XSD_INTEGER}>', is_literal=True))
    return out



def render_upsert_petition(p: dict) -> list[Triple]:
    """Public petition entry (e.g. the EU Citizens\u2019 Initiative
    register). IRI is per-system, mirroring the Disclosure convention."""
    sys_camel = p["system"].replace("-", "_").title().replace("_", "")
    iri = f"http://data.fontem.eu/id/{sys_camel}Petition/{p['petition_id']}"
    out: list[Triple] = [
        Triple(iri, RDF_TYPE, _iri(f"{FONTEM}Petition")),
        Triple(iri, f"{FONTEM}system", _lit(p["system"]) or '""', is_literal=True),
        Triple(iri, f"{FONTEM}petitionId",
               _lit(p["petition_id"]) or '""', is_literal=True),
    ]
    if title := _lit(p.get("title"), lang="en"):
        out.append(Triple(iri, RDFS_LABEL, title, is_literal=True))
    for key, pred in (
        ("status", "status"), ("registration_date", "registrationDate"),
        ("answered_date", "answeredDate"),
        ("registration_decision_celex", "registrationDecisionCelex"),
        ("support_link", "supportLink"),
    ):
        if v := _lit(p.get(key)):
            out.append(Triple(iri, f"{FONTEM}{pred}", v, is_literal=True))
    if (n := p.get("total_supporters")) is not None:
        out.append(Triple(
            iri, f"{FONTEM}totalSupporters",
            f'"{int(n)}"^^<http://www.w3.org/2001/XMLSchema#integer>',
            is_literal=True,
        ))
    for name in p.get("organizer_names") or ():
        if v := _lit(name):
            out.append(Triple(iri, f"{FONTEM}organizerName", v, is_literal=True))
    for ref in p.get("answer_refs") or ():
        if v := _lit(ref):
            out.append(Triple(iri, f"{FONTEM}answerRef", v, is_literal=True))
    return out


# Renderer registry. None = control event; sink doesn't render
# triples but uses the event for structural decisions.
RENDERERS: dict[str, Callable[[dict], list[Triple]] | None] = {
    "BeginGraphReplace": None,
    "EndGraphReplace": None,
    "UpsertCompany": render_upsert_company,
    "UpsertInvestmentFund": render_upsert_investment_fund,
    "UpsertListing": render_upsert_listing,
    "UpsertPetition": render_upsert_petition,
    "UpsertSanctionedEntity": render_upsert_sanctioned_entity,
    "UpsertFiling": render_upsert_filing,
    "UpsertAuthority": render_upsert_authority,
    "UpsertContract": render_upsert_contract,
    "UpsertTaxonomyCode": render_upsert_taxonomy_code,
    "UpsertRelationship": render_upsert_relationship,
    "UpsertDisclosure": render_upsert_disclosure,
    "UpsertExchangeRate": render_upsert_exchange_rate,
    "TranslateAuthorityName": render_translate_authority_name,
    "AssertSameAs": render_assert_same_as,
    "RetractSameAs": render_retract_same_as,
}


# Events that ENRICH a subject rather than redefine it. The sink applies
# these as a SCOPED replace — it deletes only the listed predicate(s)
# for the subject and re-inserts, instead of wiping the whole subject
# (the default Upsert semantics). Wiping would destroy the entity the
# enrichment annotates. TranslateAuthorityName adds language-tagged
# skos:altLabel triples to an Authority whose identity/name/country
# triples must survive; the Authority renderer never emits
# skos:altLabel, so clearing that predicate touches only prior
# translations.
SCOPED_REPLACE_PREDICATES: dict[str, tuple[str, ...]] = {
    "TranslateAuthorityName": (SKOS_ALT_LABEL,),
}


# Events whose triples are ADDED without deleting anything first.
#
# AssertSameAs was a scoped replace on owl:sameAs, which fixed it
# destroying the company's other attributes but replaced that bug with a
# quieter one: the scoped DELETE clears EVERY prior
# `<subject> owl:sameAs ?o` before inserting, so a subject can only ever
# hold the last equivalence written. Measured in prod 2026-09-04: 27,452
# subjects carried owl:sameAs and every single one had exactly 1 — not
# one subject had 2, from 1.34M emitted assertions across ~541k nodes.
# An entity with three duplicates kept one of them at random.
#
# Replace semantics only made sense while the event stream was a
# continuously recomputed set of guesses. It no longer is: an
# AssertSameAs is now a single approved equivalence, a discrete fact that
# accumulates. Staleness is handled by RetractSameAs, which withdraws one
# specific equivalence, rather than by every new assertion silently
# clearing the others.
ADDITIVE_EVENTS: frozenset[str] = frozenset({"AssertSameAs"})

# Events that DELETE their rendered triples instead of inserting them.
RETRACTION_EVENTS: frozenset[str] = frozenset({"RetractSameAs"})


def to_turtle(triples: list[Triple]) -> str:
    """Render a triple list as a Turtle document. No prefixes —
    we use full IRIs throughout for unambiguous parsing on the
    Virtuoso side."""
    lines = []
    for t in triples:
        s = _iri(t.s) if not t.s.startswith("<") else t.s
        p = _iri(t.p) if not t.p.startswith("<") else t.p
        o = t.o
        lines.append(f"{s} {p} {o} .")
    return "\n".join(lines) + ("\n" if lines else "")
