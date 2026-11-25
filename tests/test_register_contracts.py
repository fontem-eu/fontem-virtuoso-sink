"""A contract from a national register (Portugal's BASE): triples at the
contract's own subject, no notice."""
from virtuoso_sink.triples import FONTEM, render_upsert_contract

SUBJECT = "http://data.fontem.eu/id/Contract/base-pt:11486932"


def _base(**extra):
    payload = {
        "source": "base-pt", "source_id": "11486932", "contract_key": "base-pt:11486932",
        "source_procedure_id": "7256/2025", "title": "Exploração da Lavandaria",
        "title_lang": "pt", "value_eur": 236343.29, "signed_date": "2025-06-05",
        "publication_date": "2025-06-09", "contract_type": "Aquisição de serviços",
        "cpv": "98310000", "country": "PRT", "authority_id": "auth-1",
        "parties": [
            {"company_gmr_id": "co-win", "name": "Lavandarias Exemplo, Lda", "role": "winner"},
            {"company_gmr_id": "co-lost", "name": "Outra, Lda", "role": "named_tenderer"},
        ],
    }
    payload.update(extra)
    return payload


def _by_predicate(triples):
    out = {}
    for t in triples:
        assert t.s == SUBJECT  # one subject: the contract itself
        out.setdefault(t.p.rsplit("#", 1)[-1], []).append(t.o)
    return out


def test_register_contract_triples_sit_at_the_contract():
    p = _by_predicate(render_upsert_contract(_base()))
    assert p["source"] == ['"base-pt"'] and p["sourceId"] == ['"11486932"']
    assert p["signedDate"] == ['"2025-06-05"^^<http://www.w3.org/2001/XMLSchema#date>']
    assert p["awardedBy"] == ["<http://data.fontem.eu/id/Authority/auth-1>"]
    assert p["awardedTo"] == ["<http://data.fontem.eu/id/Company/co-win>"]  # winners only
    assert p["label"] == ['"Exploração da Lavandaria"@pt']
    assert "tedNoticeId" not in p


def test_a_malformed_date_is_left_out():
    p = _by_predicate(render_upsert_contract(_base(signed_date="05/06/2025")))
    assert "signedDate" not in p


def test_fontem_namespace_is_the_ontology():
    assert FONTEM == "http://data.fontem.eu/ontology#"
