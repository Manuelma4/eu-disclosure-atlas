"""France AMF connector. All documents here are synthetic: no real person appears in the test suite."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
from conftest import EXAMPLE_LEI, make_isin

from disclosure_atlas.connectors.base import RawDocument
from disclosure_atlas.connectors.fr_amf_pdmr import (
    LIST_URL,
    FranceAMFPDMR,
    TemplateError,
    find_isin,
    normalized_view,
    parse_amount,
    parse_template,
    parse_template_date,
    pdf_text,
    read_pdf,
    redact_position,
    split_declarant,
)
from disclosure_atlas.extraction import (
    ExtractedFiling,
    ExtractionError,
    LLMExtractor,
    OllamaProvider,
    provider_from_env,
    strict_json_schema,
)
from disclosure_atlas.extraction.evaluation import label_coverage, load_baseline, load_gold, score
from disclosure_atlas.extraction.providers import AnthropicProvider, ProviderError, parse_json_object
from disclosure_atlas.lake import Lake
from disclosure_atlas.pipeline import ingest

FR_ISIN = make_isin("FR000EXAMPL")
EVAL_DIR = Path(__file__).resolve().parents[2] / "evals" / "fr_amf_pdmr"

# --- Synthetic documents ----------------------------------------------------------------------

FR_MONTHS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre",
             "novembre", "décembre"]
EN_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
             "November", "December"]


def fr_date(d: date) -> str:
    return f"{d.day:02d} {FR_MONTHS[d.month - 1]} {d.year}"


def en_date(d: date) -> str:
    return f"{d.day:02d} {EN_MONTHS[d.month - 1]} {d.year}"


def tx(when=date(2026, 10, 16), venue="Euronext Paris", nature=("Acquisition", "Acquisition"),
       instrument=("Action", "Share"), isin=FR_ISIN, lines=(("5.6723 Euro", "2 738.0000"),),
       aggregated=("5.6723 Euro", "2 738.0000"), linked=False):
    return dict(when=when, venue=venue, nature=nature, instrument=instrument, isin=isin, lines=lines,
                aggregated=aggregated, linked=linked)


def amf_text(declarant="Camille Exemple, Directeur Général", issuer="EXEMPLE INDUSTRIES", lei=EXAMPLE_LEI,
             transactions=None, amendment=("Notification initiale", "Initial notification"), english=True,
             numero="2026DD0000001", reference=FR_ISIN, published=date(2026, 10, 19)):
    """Text as pdfplumber returns it for a BDIF notification: French version, then English version."""
    transactions = transactions or [tx()]
    many = len(transactions) > 1
    fr = [f"{numero} {fr_date(published)}", f"{reference} - DD100001", "INFORMATION",
          "Déclaration individuelle relative aux opérations des personnes",
          "mentionnées à l’article L.621-18-2 du Code monétaire et financier sur les titres de la société",
          "LA PRESENTE NOTIFICATION N’A PAS FAIT L’OBJET D’UN CONTROLE DE L’AMF ET EST ETABLIE",
          "SOUS LA RESPONSABILITE EXCLUSIVE DU DECLARANT.",
          "NOM /FONCTION DE LA PERSONNE EXERCANT DES RESPONSABILITES DIRIGEANTES OU DE LA",
          "PERSONNE ETROITEMENT LIEE :", declarant, "NOTIFICATION INITIALE / MODIFICATION:", amendment[0],
          "COORDONNEES DE L’EMETTEUR", f"NOM : {issuer}", f"LEI : {lei}"]
    en = [f"{numero} {en_date(published)}", f"{reference} - DD100001", "INFORMATION",
          "Individual notification relating to transactions by persons referred to in Article L.621-18-2 of the "
          "Monetary and", "Financial Code on the securities of the company",
          "NAME / POSITION – STATUS OF THE PERSON DISCHARGING MANAGERIAL RESPONSABILITIES /",
          "PERSON CLOSELY ASSOCIATED:", declarant.replace("personne morale liée à", "legal person closely "
                                                          "associated with"),
          "INITIAL NOTIFICATION / AMENDMENT:", amendment[1], "DETAILS OF THE ISSUER", f"NAME : {issuer}",
          f"LEI : {lei}"]
    for i, t in enumerate(transactions, start=1):
        fr += [f"DETAIL DE LA TRANSACTION {i}" if many else "DETAIL DE LA TRANSACTION",
               f"DATE DE LA TRANSACTION : {fr_date(t['when'])}", f"LIEU DE LA TRANSACTION : {t['venue']}",
               f"NATURE DE LA TRANSACTION : {t['nature'][0]}",
               f"DESCRIPTION DE L’INSTRUMENT FINANCIER : {t['instrument'][0]}",
               f"CODE D’IDENTIFICATION DE L’INSTRUMENT FINANCIER : {t['isin']}",
               "INFORMATION DETAILLEE PAR OPERATION"]
        en += [f"DETAIL OF THE TRANSACTION {i}" if many else "DETAIL OF THE TRANSACTION",
               f"DATE OF THE TRANSACTION : {en_date(t['when'])}", f"PLACE OF THE TRANSACTION : {t['venue']}",
               f"NATURE OF THE TRANSACTION : {t['nature'][1]}",
               f"DESCRIPTION OF THE FINANCIAL INSTRUMENT, TYPE OF INSTRUMENT : {t['instrument'][1]}",
               f"IDENTIFICATION CODE : {t['isin']}", "DETAILED OPERATION INFORMATION"]
        for price, volume in t["lines"]:
            fr += [f"PRIX UNITAIRE : {price}", f"VOLUME : {volume}"]
            en += [f"PRICE : {price}", f"VOLUME : {volume}"]
        fr += ["INFORMATIONS AGREGEES", f"PRIX : {t['aggregated'][0]}", f"VOLUME : {t['aggregated'][1]}",
               "TRANSACTION LIEE A L’EXERCICE DE PROGRAMMES D’OPTIONS SUR ACTIONS OU SUR UNE ATTRIBUTION",
               f"D’ACTIONS GRATUITES OU DE PERFORMANCES : {'OUI' if t['linked'] else 'NON'}"]
        en += ["AGGREGATED INFORMATION", f"PRICE : {t['aggregated'][0]}",
               f"AGGREGATED VOLUME : {t['aggregated'][1]}",
               "TRANSACTION LINKED TO THE EXERCISE OF A SHARE OPTION PROGRAM OR AN ALLOCATION OF BONUS",
               f"OR PERFORMANCE SHARES : {'YES' if t['linked'] else 'NO'}"]
    fr += [f"DATE DE RECEPTION DE LA NOTIFICATION : {fr_date(published)}", "COMMENTAIRES :",
           "Ordres passés par un prestataire de services d'investissement.",
           "\"Les données à caractère personnel collectées par le biais de ce formulaire font l’objet d’un "
           "traitement\"."]
    en += [f"DATE OF RECEIPT OF THE NOTIFICATION : {en_date(published)}", "COMMENTS :",
           "\"Personal data collected through this form is processed automatically.\""]
    return "\n".join(fr + (en if english else []))


def make_pdf(pages: list[list[str]]) -> bytes:
    """A minimal valid PDF (Helvetica, WinAnsi) with one text line per entry: enough for pdfplumber."""

    def escape(text: str) -> bytes:
        raw = text.encode("cp1252")
        return raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")

    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"]
    kids = []
    for lines in pages:
        stream = b"BT /F1 8 Tf 30 810 Td 11 TL\n" + b"".join(b"(" + escape(line) + b") Tj T*\n" for line in lines)
        stream += b"ET"
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        content_ref = len(objects)
        objects.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents %d 0 R "
                       b"/Resources << /Font << /F1 3 0 R >> >> >>" % content_ref)
        kids.append(b"%d 0 R" % len(objects))
    objects[1] = b"<< /Type /Pages /Kids [" + b" ".join(kids) + b"] /Count %d >>" % len(kids)
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


def pdf_of(text: str) -> bytes:
    lines = text.split("\n")
    return make_pdf([lines[i:i + 70] for i in range(0, len(lines), 70)])


def doc_of(text: str, numero="2026DD0000001", published="2026-10-19T18:10:09.68+02:00") -> RawDocument:
    return RawDocument(
        source="fr_amf_pdmr", url="https://bdif.amf-france.org/back/api/v1/documents/2026/x/y.pdf", params={},
        content=pdf_of(text), content_type="application/pdf", fetched_at=datetime(2026, 10, 20, 6, tzinfo=UTC),
        suffix=".pdf", meta={"kind": "filing", "numero": numero, "published_at": published},
    )


def parse(text: str, ctx, **kwargs):
    return list(FranceAMFPDMR(http=object(), extractor=None).parse(doc_of(text, **kwargs), ctx))


# --- Template parsing -------------------------------------------------------------------------

def test_text_helpers():
    assert parse_template_date("16 octobre 2026") == date(2026, 10, 16)
    assert parse_template_date("1er août 2026") == date(2026, 8, 1)
    assert parse_template_date("16 October 2026") == date(2026, 10, 16)
    assert parse_template_date("31 février 2026") is None
    assert parse_amount("2 738.0000") == (2738.0, None)
    assert parse_amount("5.6723 Euro") == (5.6723, "EUR")
    assert parse_amount("1 000.0000 Livre Sterling") == (1000.0, "GBP")
    assert parse_amount("1.4877 Dollar des États-Unis (Même jour)") == (1.4877, "USD")
    assert find_isin(f"{FR_ISIN} – ALEXP") == FR_ISIN
    assert find_isin(f"xpar{FR_ISIN}") == FR_ISIN
    assert find_isin("ALEXP") is None and find_isin(None) is None


def test_pdf_round_trip_reads_the_french_version_only():
    filing = read_pdf(pdf_of(amf_text()))
    assert filing.declarant_name == "Camille Exemple" and filing.declarant_position == "Directeur Général"
    assert filing.issuer_name == "EXEMPLE INDUSTRIES" and filing.issuer_lei == EXAMPLE_LEI
    assert filing.reference_isin == FR_ISIN and not filing.is_amendment
    (t,) = filing.transactions
    assert t.transaction_date == date(2026, 10, 16) and t.nature == "Acquisition" and t.instrument == "Action"
    assert [(line.price, line.volume) for line in t.lines] == [(5.6723, 2738.0)]
    assert (t.aggregated_price, t.aggregated_volume, t.currency) == (5.6723, 2738.0, "EUR")
    assert t.linked_to_share_option_programme is False
    assert pdf_text(pdf_of("Déclaration – l’AMF « test »")).strip() == "Déclaration – l’AMF « test »"


def test_english_only_text_parses_the_same_way():
    text = amf_text()
    english = text[text.index("2026DD0000001 19 October"):]
    fr, en = parse_template(text), parse_template(english)
    assert (en.declarant_name, en.issuer_name, en.issuer_lei, en.reference_isin) == \
        (fr.declarant_name, fr.issuer_name, fr.issuer_lei, fr.reference_isin)
    keep = {"transaction_date", "venue", "isin", "currency", "lines", "aggregated_price", "aggregated_volume"}
    assert [t.model_dump(include=keep) for t in en.transactions] == \
        [t.model_dump(include=keep) for t in fr.transactions]
    assert (fr.transactions[0].instrument, en.transactions[0].instrument) == ("Action", "Share")


def test_open_market_purchase_record(ctx):
    (r,) = parse(amf_text(), ctx)
    assert (r.source, r.jurisdiction, r.parser) == ("fr_amf_pdmr", "FR", "fr_amf_pdmr@1")
    assert r.published_at == datetime(2026, 10, 19, 16, 10, 9, 680000, tzinfo=UTC)
    assert r.transaction_date == date(2026, 10, 16)
    assert (r.nature, r.direction, r.instrument_type, r.pdmr_role) == ("buy", 1, "share", "ceo")
    assert r.isin == FR_ISIN and r.issuer_lei == EXAMPLE_LEI and r.currency == "EUR"
    assert r.amount == pytest.approx(5.6723 * 2738) and r.on_venue is True
    assert r.source_url == "https://bdif.amf-france.org/fr/details/2026DD0000001"
    assert r.extraction_confidence is None and r.notifier_name is None and not r.closely_associated
    assert "camille" not in r.model_dump_json().casefold()


def test_one_record_per_price_volume_line_with_stable_ids(ctx):
    text = amf_text(transactions=[
        tx(lines=(("10.0000 Euro", "100.0000"), ("11.0000 Euro", "300.0000")), aggregated=("10.7500 Euro", "400")),
        tx(when=date(2026, 10, 17), nature=("Cession", "Disposal"), lines=(("12.0000 Euro", "50.0000"),),
           aggregated=("12.0000 Euro", "50.0000")),
    ])
    records = parse(text, ctx)
    assert [(r.nature, r.volume, r.price) for r in records] == [
        ("buy", 100.0, 10.0), ("buy", 300.0, 11.0), ("sell", 50.0, 12.0)]
    assert sum(r.amount for r in records if r.nature == "buy") == pytest.approx(10.75 * 400)
    assert len({r.record_id for r in records}) == 3
    assert [r.record_id for r in parse(text, ctx)] == [r.record_id for r in records]


def test_closely_associated_legal_entity_links_to_the_manager(ctx):
    own = parse(amf_text(declarant="Camille Exemple, Président-directeur général"), ctx)[0]
    linked = parse(amf_text(
        declarant="EXEMPLE FAMILLE SAS personne morale liée à Camille Exemple, Président-directeur général"), ctx)[0]
    assert linked.notifier_is_legal_entity and linked.notifier_name == "EXEMPLE FAMILLE SAS"
    assert linked.closely_associated and linked.pdmr_id == own.pdmr_id and linked.notifier_id != own.pdmr_id
    assert linked.pdmr_role == "ceo" and "camille" not in linked.model_dump_json().casefold()


def test_closely_associated_natural_person_stays_pseudonymous(ctx):
    (r,) = parse(amf_text(declarant="Dominique Exemple personne liée à Camille Exemple, Administrateur"), ctx)
    assert r.closely_associated and r.notifier_name is None and not r.notifier_is_legal_entity
    assert r.pdmr_id != r.notifier_id and r.pdmr_role == "board_member"
    assert "dominique" not in r.model_dump_json().casefold()


def test_entity_named_after_its_manager_is_not_stored(ctx):
    (r,) = parse(amf_text(declarant="Camille Exemple personne morale liée à Camille Exemple, Gérant"), ctx)
    assert r.notifier_name is None and "camille" not in r.model_dump_json().casefold()


def test_legal_form_printed_twice_is_deduplicated(ctx):
    (r,) = parse(amf_text(declarant="EXEMPLE PARTICIPATIONS SE SE, Membre du conseil d'administration"), ctx)
    assert r.notifier_name == "EXEMPLE PARTICIPATIONS SE" and r.pdmr_role == "board_member"


def test_names_in_free_text_are_redacted(ctx):
    assert redact_position("Épouse de M. Camille Exemple, Directeur Général") == "[redacted]"
    assert redact_position("Holding contrôlée par Camille Exemple") == "Holding [redacted]"
    assert redact_position("Membre du Comité exécutif") == "Membre du Comité exécutif"
    (r,) = parse(amf_text(declarant="EXEMPLE HOLDING SAS, M. Alex Exemple et M. Sam Exemple, membres du conseil "
                                    "d'administration"), ctx)
    assert r.pdmr_role_raw == "[redacted]" and r.pdmr_role == "board_member"
    (r,) = parse(amf_text(declarant="Camille Exemplaire, Administratrice",
                          transactions=[tx(nature=("Donation de Camille Exemplaire", "Gift"))]), ctx)
    assert r.nature == "gift" and "exemplaire" not in r.model_dump_json().casefold()


def test_family_name_shared_with_the_issuer_is_not_redacted(ctx):
    (r,) = parse(amf_text(declarant="Camille Exemple, Administrateur de EXEMPLE SE", issuer="EXEMPLE SE"), ctx)
    assert r.pdmr_role_raw == "Administrateur de EXEMPLE SE"


def test_split_declarant():
    assert split_declarant("A SAS personne morale liée à B C, PDG") == ("A SAS", "B C, PDG", True)
    assert split_declarant("A legal person closely associated with B, CEO") == ("A", "B, CEO", True)
    assert split_declarant("A personne physique liée à B, PDG") == ("A", "B, PDG", False)
    assert split_declarant("A personne liée à B, PDG") == ("A", "B, PDG", None)
    assert split_declarant("A B, PDG") == ("A B, PDG", None, None)


def test_amendment_currencies_venues_and_reference_isin(ctx):
    records = parse(amf_text(amendment=("Modification", "Amendment"), transactions=[
        tx(venue="Hors plateforme de négociation", isin=""),
        tx(venue="MTF hors Dark Pools", lines=(("2.1020 Livre Sterling", "100"),), aggregated=("2.1020 Livre "
                                                                                               "Sterling", "100")),
        tx(venue="Nasdaq Global Market", instrument=("American Depository Shares", "American Depository Shares"),
           isin="", lines=(("1.4877 Dollar des États-Unis (Même jour)", "30 000.0000"),),
           aggregated=("1.4877 Euro", "30 000.0000")),
        tx(instrument=("Parts de FCPE", "Units"), isin="FCPE 123"),
    ]), ctx)
    assert all(r.is_amendment for r in records)
    assert [r.on_venue for r in records] == [False, True, True, True]
    assert [r.currency for r in records] == ["EUR", "GBP", "USD", "EUR"]
    assert records[0].isin == FR_ISIN  # reference ISIN of the filing, for a share
    assert records[2].isin is None and records[2].instrument_type == "share"  # ADSs have their own ISIN
    assert records[3].isin is None and records[3].instrument_type == "other"


def test_linked_to_share_option_programme(ctx):
    (r,) = parse(amf_text(transactions=[tx(nature=("Livraison d'actions de performance", "Other"), linked=True,
                                           lines=(("0.0000 Euro", "1 500.0000"),),
                                           aggregated=("0.0000 Euro", "1 500.0000"))]), ctx)
    assert r.linked_to_share_option_programme is True and r.nature == "grant" and r.amount == 0.0


@pytest.mark.parametrize("text, message", [
    ("Nothing to see", "no transaction block"),
    (amf_text().replace("NOM : EXEMPLE INDUSTRIES", "NOM :"), "no issuer name"),
    (amf_text().replace("16 octobre 2026", "seize octobre"), "unreadable date"),
    (amf_text().replace("VOLUME : 2 738.0000", "VOLUME : n/a", 1), "unreadable price or volume"),
    (amf_text(transactions=[tx(lines=(("1.0000 Euro", "1"), ("1.0000 Livre Sterling", "1")))]),
     "several currencies"),
])
def test_template_errors(text, message):
    with pytest.raises(TemplateError, match=message):
        parse_template(text)


# --- Fetch, LLM fallback, pipeline ------------------------------------------------------------

def listing_item(numero, path="2026/{n}/ABC.pdf", issuer="EXEMPLE INDUSTRIES"):
    return {"numero": numero, "datePublication": "2026-10-19T18:10:09.68+02:00",
            "dateInformation": "2026-10-19T00:00:00", "langue": "FR", "version": 1,
            "documents": [{"nomFichier": f"{numero}.pdf", "path": path.format(n=numero), "accessible": True}],
            "societes": [{"raisonSociale": issuer, "role": "SocieteConcernee"}]}


class FakeBDIF:
    """Serves a 150-item listing over two pages; one document is withdrawn (451), one is unreadable."""

    def __init__(self, texts):
        self.texts = texts
        self.calls = []

    def get(self, url, params=None):
        self.calls.append((url, params))
        request = httpx.Request("GET", url, params=params)
        if url == LIST_URL:
            items = [listing_item(n) for n in self.texts]
            page = items[params["From"]:params["From"] + params["Size"]]
            body = json.dumps({"result": page, "total": len(items), "aggregations": {}}).encode()
            return httpx.Response(200, content=body, headers={"content-type": "application/json"}, request=request)
        numero = url.split("/")[-2]
        if self.texts[numero] is None:
            response = httpx.Response(451, request=request)
            raise httpx.HTTPStatusError("unavailable", request=request, response=response)
        return httpx.Response(200, content=pdf_of(self.texts[numero]), headers={"content-type": "application/pdf"},
                              request=request)


def test_fetch_pages_listing_and_skips_unavailable_documents(tmp_path):
    texts = {f"2026DD{i:07d}": amf_text(numero=f"2026DD{i:07d}") for i in range(150)}
    texts["2026DD0000007"] = None
    http = FakeBDIF(texts)
    connector = FranceAMFPDMR(http=http, extractor=None)
    report = ingest(connector, Lake(tmp_path), date(2026, 10, 19), date(2026, 10, 19))
    listings = [p for u, p in http.calls if u == LIST_URL]
    assert [p["From"] for p in listings] == [0, 100]
    assert listings[0]["DateDebut"] == "2026-10-18T22:00:00.000Z"  # Paris midnight, CEST
    assert listings[0]["DateFin"] == "2026-10-19T21:59:59.999Z"
    assert report.documents == 2 + 149 and report.records == 149 and not report.warnings


class FakeProvider:
    model = "fake-model"

    def __init__(self, answers):
        self.answers = list(answers)
        self.prompts = []

    def complete_json(self, system, document, schema):
        self.prompts.append(document)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def llm_answer(**overrides):
    answer = {
        "declarant_name": "Camille Exemple", "declarant_is_legal_entity": False, "linked_pdmr_name": None,
        "declarant_position": "Directeur Général", "is_amendment": False, "amendment_details": None,
        "issuer_name": "EXEMPLE INDUSTRIES",
        "issuer_lei": EXAMPLE_LEI, "reference_isin": None,
        "transactions": [{
            "transaction_date": "2026-10-16", "venue": "Euronext Paris", "nature": "Acquisition",
            "instrument": "Action", "isin": FR_ISIN, "currency": "EUR",
            "lines": [{"price": 5.5, "volume": 100.0}], "aggregated_price": 5.5, "aggregated_volume": 100.0,
            "linked_to_share_option_programme": False,
            "confidence": {"transaction_date": 0.99, "venue": 0.9, "nature": 0.97, "instrument": 0.95,
                           "isin": 0.99, "price_volume": 0.8},
        }],
        "confidence": {"declarant": 0.95, "linked_pdmr": 0.99, "position": 0.9, "amendment": 0.99,
                       "issuer_name": 0.99, "issuer_lei": 0.98},
    }
    answer.update(overrides)
    return answer


def test_llm_fallback_runs_only_when_the_parser_fails(tmp_path, ctx):
    broken = amf_text(numero="2026DD0000002").replace("NATURE DE LA TRANSACTION : Acquisition",
                                                      "NATURE DE LA TRANSACTION :")
    texts = {"2026DD0000001": amf_text(), "2026DD0000002": broken}
    provider = FakeProvider([{"not": "valid"}, llm_answer()])
    connector = FranceAMFPDMR(http=FakeBDIF(texts), extractor=LLMExtractor(provider))
    docs = list(connector.fetch(date(2026, 10, 19), date(2026, 10, 19)))
    assert [d.meta["kind"] for d in docs] == ["listing", "filing", "filing", "llm_extraction"]
    assert len(provider.prompts) == 2  # one invalid answer, one retry, and only for the broken document
    records = [r for d in docs for r in connector.parse(d, ctx)]
    llm = [r for r in records if r.parser.startswith("llm:")]
    assert len(records) == 2 and len(llm) == 1
    assert llm[0].parser == "llm:fake-model@fr-amf-1" and llm[0].extraction_confidence == 0.8
    assert "camille" not in llm[0].model_dump_json().casefold()
    report = ingest(FranceAMFPDMR(http=FakeBDIF(texts), extractor=LLMExtractor(FakeProvider([llm_answer()]))),
                    Lake(tmp_path), date(2026, 10, 19), date(2026, 10, 19))
    assert report.records == 2 and not report.warnings


def test_without_an_llm_failures_are_reported_not_fatal(tmp_path):
    texts = {"2026DD0000001": amf_text(), "2026DD0000002": "garbage"}
    report = ingest(FranceAMFPDMR(http=FakeBDIF(texts), extractor=None), Lake(tmp_path),
                    date(2026, 10, 19), date(2026, 10, 19))
    assert report.records == 1
    assert report.warnings == ["2026DD0000002: deterministic parser failed (no transaction block); "
                               "no LLM fallback configured"]


@pytest.mark.parametrize("field", ["price", "volume", "aggregated_price", "aggregated_volume"])
def test_llm_retries_quoted_amounts(field):
    invalid, valid = llm_answer(), llm_answer()
    tx = invalid["transactions"][0]
    target = tx if field.startswith("aggregated_") else tx["lines"][0]
    target[field] = "1e3"
    valid["transactions"][0]["lines"][0]["volume"] = 100
    provider = FakeProvider([invalid, valid])
    result = LLMExtractor(provider).extract("fixture")
    assert len(provider.prompts) == 2
    assert result.filing.transactions[0].lines[0].volume == 100


@pytest.mark.parametrize("value", [True, False, "0.95"])
@pytest.mark.parametrize("level", ["filing", "transaction"])
def test_llm_retries_nonnumeric_confidence(level, value):
    invalid, valid = llm_answer(), llm_answer()
    if level == "filing":
        invalid["confidence"]["issuer_name"] = value
    else:
        invalid["transactions"][0]["confidence"]["price_volume"] = value
    valid["confidence"]["issuer_name"] = 1
    valid["transactions"][0]["confidence"]["price_volume"] = 0
    provider = FakeProvider([invalid, valid])
    result = LLMExtractor(provider).extract("fixture")
    assert len(provider.prompts) == 2
    assert result.filing.confidence.issuer_name == 1
    assert result.filing.transactions[0].confidence.price_volume == 0


def test_llm_extractor_gives_up_after_its_attempts():
    provider = FakeProvider([ProviderError("refusal"), llm_answer(transactions=[])])
    with pytest.raises(ExtractionError, match="refusal; no transaction extracted"):
        LLMExtractor(provider).extract("text")


def test_strict_schema_is_closed_and_self_contained():
    schema = strict_json_schema(ExtractedFiling)
    assert "$defs" not in json.dumps(schema) and "$ref" not in json.dumps(schema)

    def objects(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                yield node
            for value in node.values():
                yield from objects(value)
        elif isinstance(node, list):
            for value in node:
                yield from objects(value)

    for node in objects(schema):
        assert node["additionalProperties"] is False and set(node["required"]) == set(node["properties"])


def test_provider_from_env():
    assert provider_from_env({}) is None
    assert provider_from_env({"ATLAS_LLM_PROVIDER": "none", "ANTHROPIC_API_KEY": "x"}) is None
    ollama = provider_from_env({"OLLAMA_HOST": "gpu-box:11434"})
    assert isinstance(ollama, OllamaProvider) and ollama.host == "http://gpu-box:11434"
    assert provider_from_env({"ATLAS_LLM_PROVIDER": "ollama", "ATLAS_LLM_MODEL": "m"}).model == "m"
    with pytest.raises(ValueError):
        provider_from_env({"ATLAS_LLM_PROVIDER": "other"})


def test_parse_json_object_tolerates_fences_and_prose():
    assert parse_json_object('{"a": 1}') == {"a": 1}
    assert parse_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_object('Here it is: {"a": {"b": 2}} Done.') == {"a": {"b": 2}}
    with pytest.raises(ProviderError):
        parse_json_object("no json")


def test_ollama_provider_sends_the_schema(monkeypatch):
    seen = {}

    def fake_post(url, json, timeout):
        seen.update(url=url, payload=json)
        return httpx.Response(200, json={"message": {"content": '{"ok": true}'}}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    assert OllamaProvider(model="m", host="http://localhost:11434").complete_json("s", "d", {"type": "object"}) == \
        {"ok": True}
    assert seen["url"] == "http://localhost:11434/api/chat" and seen["payload"]["format"] == {"type": "object"}


@pytest.fixture
def anthropic_reply():
    class Block:
        type, text = "text", '{"ok": true}'

    class Message:
        stop_reason, content = "end_turn", [Block()]

    class Stream:
        def __init__(self, kwargs):
            self.kwargs = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get_final_message(self):
            return Message()

    class Messages:
        def stream(self, **kwargs):
            self.kwargs = kwargs
            return Stream(kwargs)

    class Client:
        class beta:  # noqa: N801 - mirrors the SDK attribute
            messages = Messages()

    return AnthropicProvider(client=Client()), Message, Client.beta.messages


def test_anthropic_provider_requests_structured_output(anthropic_reply):
    provider, _, messages = anthropic_reply
    assert provider.model == "claude-opus-5-5"
    assert provider.complete_json("system", "document", {"type": "object"}) == {"ok": True}
    kwargs = messages.kwargs
    assert kwargs["output_config"]["format"] == {"type": "json_schema", "schema": {"type": "object"}}
    assert kwargs["model"] == "claude-opus-5-5" and kwargs["fallbacks"] == "default"


@pytest.mark.parametrize("reason", ["pause_turn", "tool_use", "max_tokens", "refusal", None])
def test_anthropic_rejects_an_unfinished_turn_with_parseable_json(anthropic_reply, reason):
    provider, message, _ = anthropic_reply
    message.stop_reason = reason
    with pytest.raises(ProviderError):
        provider.complete_json("system", "document", {"type": "object"})


@pytest.mark.parametrize("role, block", [
    ("user", None), ("assistant", "tool_use"), ("assistant", "server_tool_use"),
])
def test_anthropic_rejects_non_answer_turns_with_valid_filing_text(anthropic_reply, role, block):
    from types import SimpleNamespace

    provider, message, _ = anthropic_reply
    message.role = role
    if block:
        message.content.append(SimpleNamespace(type=block))
    with pytest.raises(ProviderError):
        provider.complete_json("system", "document", {})


def test_anthropic_reads_the_entire_text_answer(anthropic_reply):
    from types import SimpleNamespace

    provider, message, _ = anthropic_reply
    message.content = [SimpleNamespace(type="thinking"), SimpleNamespace(type="text", text='{"ok":'),
                       SimpleNamespace(type="text", text="true}")]
    assert provider.complete_json("system", "document", {}) == {"ok": True}
    for tail in ('{"ok": false}', None):
        message.content.append(SimpleNamespace(type="text", text=tail))
        with pytest.raises(ProviderError):
            provider.complete_json("system", "document", {})
        message.content.pop()


# --- Evaluation gate --------------------------------------------------------------------------

@pytest.mark.parametrize("case", ["array", "missing text", "empty text", "numeric text", "missing labels"])
def test_gold_documents_require_text_and_labels_before_scoring(tmp_path, case):
    doc = {"id": "test", "text": "fixture", "labels": parse_template(amf_text()).model_dump(mode="json")}
    if case == "array":
        doc = [doc]
    elif case.startswith("missing"):
        del doc[case.split()[1]]
    else:
        doc["text"] = "  " if case == "empty text" else 123
    (tmp_path / "bad.json").write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError, match=r"bad\.json"):
        load_gold(tmp_path)


@pytest.mark.parametrize("invalid", [{"volume": float("inf")}, {"volume": float("nan")},
                                     {"volume": [1]}, {" ": 1}, {1: "volume"}])
def test_scoring_checks_normalized_fields_on_both_sides(invalid):
    from disclosure_atlas.extraction.evaluation import GoldCase

    labels = parse_template(amf_text())
    for gold, prediction in [(invalid, {}), ({}, invalid)]:
        case = GoldCase("fixture", "fixture", labels, gold)
        with pytest.raises(ValueError, match="finite scalar normalized"):
            score([(case, labels)], normalize=lambda _: prediction)


@pytest.mark.parametrize("case_id", [None, 42, "", "   ", ["fixture"]])
def test_scoring_requires_an_identifiable_filing_even_when_unread(case_id):
    from disclosure_atlas.extraction.evaluation import GoldCase

    labels = parse_template(amf_text())
    case = GoldCase(case_id, "fixture", labels, {})
    with pytest.raises(ValueError, match="nonblank filing ID"):
        score([(case, None)])


def test_scoring_cannot_count_a_filing_twice_across_prediction_batches():
    from disclosure_atlas.extraction.evaluation import GoldCase

    labels = parse_template(amf_text())
    first = GoldCase("first", "fixture", labels, {})
    second = GoldCase("second", "fixture", labels, {})
    assert score(iter([(first, labels), (second, None)])).documents == 2
    with pytest.raises(ValueError, match="filing ID"):
        score(iter([(first, labels), (second, None), (first, None)]))


def test_label_coverage_cannot_hide_a_filing_by_overwriting_its_paths():
    from disclosure_atlas.extraction.evaluation import GoldCase

    labels = parse_template(amf_text())
    first = GoldCase("first", "fixture", labels, {"volume": 5})
    second = GoldCase("second", "fixture", labels, {})
    assert label_coverage(iter([first, second])) == label_coverage([second, first])
    with pytest.raises(ValueError, match="Duplicate filing ID"):
        label_coverage(iter([first, second, GoldCase("first", "fixture", labels, {})]))
    with pytest.raises(ValueError, match="nonblank filing ID"):
        label_coverage([GoldCase("  ", "fixture", labels, {})])


def test_label_coverage_only_fingerprints_scorable_cases():
    from disclosure_atlas.extraction.evaluation import GoldCase

    labels = parse_template(amf_text())
    valid = GoldCase("first", "fixture", labels, {"volume": 5})
    corrected = GoldCase("first", "fixture", labels, {"volume": 7})
    assert label_coverage([valid]) == label_coverage([corrected])
    # A list would otherwise receive the same coverage digest as a scalar.
    for invalid in ({"volume": [5]}, {"volume": float("inf")}, {" ": 1}, None):
        with pytest.raises(ValueError, match="finite scalar normalized"):
            label_coverage(iter([GoldCase("first", "fixture", labels, invalid)]))
    with pytest.raises(ValueError, match="No labelled filings"):
        label_coverage(iter(()))


def test_evaluation_requires_gold_documents(tmp_path):
    with pytest.raises(ValueError, match="No labelled filings"):
        load_gold(tmp_path)
    with pytest.raises(ValueError, match="No labelled filings"):
        score(iter(()))


@pytest.mark.parametrize("case_id", ["", "  ", 42, None, "case-1"])
def test_gold_cases_need_distinct_nonblank_ids(tmp_path, case_id):
    labels = parse_template(amf_text()).model_dump(mode="json")
    for index, value in enumerate(("case-1", case_id)):
        (tmp_path / f"{index}.json").write_text(json.dumps({"id": value, "text": "fixture", "labels": labels}))
    with pytest.raises(ValueError, match="filing ID"):
        load_gold(tmp_path)


@pytest.mark.parametrize(("expected", "actual"), [(10**400, 1.0), (1.0, 10**400)],
                         ids=["large-gold", "large-prediction"])
def test_extreme_normalized_integer_scores_as_a_mismatch(expected, actual):
    from disclosure_atlas.extraction.evaluation import GoldCase

    labels = parse_template(amf_text())
    case = GoldCase("fixture", "fixture", labels, {"volume": expected})
    report = score([(case, labels)], normalize=lambda _: {"volume": actual})
    field = report.fields["normalized.volume"]
    assert (field.tp, field.fp, field.fn) == (0, 1, 1)
    assert report.errors == [("fixture", "normalized.volume", expected, actual)]


@pytest.mark.parametrize(("expected", "actual"), [("0007", 7.0), (7.0, "7"), ("1e3", 1000.0)])
def test_evaluation_preserves_numeric_looking_text(expected, actual):
    from disclosure_atlas.extraction.evaluation import GoldCase

    labels = parse_template(amf_text())
    case = GoldCase("fixture", "fixture", labels, {"reference": expected, "volume": 7})
    report = score([(case, labels)], normalize=lambda _: {"reference": actual, "volume": 7.0})
    field = report.fields["normalized.reference"]
    assert (field.tp, field.fp, field.fn) == (0, 1, 1)
    assert report.fields["normalized.volume"].tp == 1
    assert report.errors == [("fixture", "normalized.reference", expected, actual)]


@pytest.mark.parametrize(("expected", "actual"), [(True, 1), (0, False), (False, 0.0), (1.0, True)])
def test_evaluation_distinguishes_normalized_flags_from_numbers(expected, actual):
    from disclosure_atlas.extraction.evaluation import GoldCase

    labels = parse_template(amf_text())
    case = GoldCase("fixture", "fixture", labels, {"closely_associated": expected})
    report = score([(case, labels)], normalize=lambda _: {"closely_associated": actual})
    field = report.fields["normalized.closely_associated"]
    assert (field.tp, field.fp, field.fn) == (0, 1, 1)
    assert report.errors == [("fixture", "normalized.closely_associated", expected, actual)]
    assert not score([(case, labels)], normalize=lambda _: case.normalized).errors


@pytest.mark.parametrize("extra", [
    '"id": "another",',
    '"normalized": {"closely_associated": true, "closely_associated": false},',
])
def test_gold_cases_reject_duplicate_json_keys_at_any_depth(tmp_path, extra):
    labels = parse_template(amf_text()).model_dump_json()
    raw = f'{{{extra} "id": "example", "text": "fixture", "labels": {labels}}}'
    (tmp_path / "ambiguous.json").write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate JSON key.*ambiguous.json"):
        load_gold(tmp_path)


@pytest.mark.parametrize("normalized", [
    "null", "[]", '{"flag": NaN}', '{"price": 1e500}', '{"x": [1]}', '{" ": null}',
])
def test_gold_normalized_labels_must_be_finite_scalar_fields(tmp_path, normalized):
    labels = parse_template(amf_text()).model_dump_json()
    raw = f'{{"id": "sample", "text": "fixture", "labels": {labels}, "normalized": {normalized}}}'
    (tmp_path / "bad.json").write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError, match="normalized.*bad.json"):
        load_gold(tmp_path)


def test_micro_scores_reflect_each_report_snapshot():
    from disclosure_atlas.extraction.evaluation import FieldScore, Report

    report = Report()
    assert report.to_json()["micro"] == {"precision": 1.0, "recall": 1.0}
    report.fields.update(price=FieldScore(tp=3, fp=1), volume=FieldScore(tp=1, fn=4))
    assert report.to_json()["micro"] == {"precision": 0.8, "recall": 0.5}
    assert "micro precision 0.8000, micro recall 0.5000" in report.summary()
    report.fields["volume"].fn = 0
    assert report.to_json()["micro"]["recall"] == 1.0


def test_evaluation_errors_preserve_dates_in_json():
    from disclosure_atlas.extraction.evaluation import GoldCase

    labels = parse_template(amf_text())
    predicted = labels.model_copy(deep=True)
    predicted.transactions[0].transaction_date = date(2001, 1, 1)
    case = GoldCase("fixture", "fixture", labels, {})
    report = score([(case, predicted)])
    errors = json.loads(json.dumps(report.to_json()))["errors"]
    assert errors == [["fixture", "transactions[0].transaction_date",
                       labels.transactions[0].transaction_date.isoformat(), "2001-01-01"]]


@pytest.mark.parametrize(("title", "expected"), [
    ("Directeur Général des Fonctions Centrales et membre du Directoire", "executive"),
    ("Directrice générale des fonctions support", "executive"),
    ("PRESIDENT DIRECTEUR GENERAL DE NORD, FILIALE DIRECTE DE L'EMETTEUR", "executive"),
    ("Directrice générale de Sud, filiale du groupe", "executive"),
    ("Président-Directeur général de Exemple Industries", "ceo"),
    ("Directeur général, administrateur de la filiale", "ceo"),
    ("Directeur général de Exemple Industries, filiale du groupe Nord", "ceo"),
    ("Directeur général des fonctions centrales ; CEO", "ceo"),
])
def test_issuer_role_distinguishes_functional_and_subsidiary_titles(title, expected):
    from disclosure_atlas.connectors.fr_amf_pdmr import normalized_view

    filing = parse_template(amf_text()).model_copy(update={"declarant_position": title})
    assert normalized_view(filing)["pdmr_role"] == expected


def test_gold_set_has_no_real_names_and_enough_filings():
    gold = load_gold(EVAL_DIR / "gold")
    assert len(gold) >= 50
    for case in gold:
        names = [case.labels.declarant_name, case.labels.linked_pdmr_name]
        assert all(name is None or "Exemple" in name or "Synthetic" in name for name in names), case.id


@pytest.fixture
def evaluation_cli(tmp_path):
    import runpy

    script = tmp_path / "run_eval.py"
    script.write_bytes((EVAL_DIR / script.name).read_bytes())
    main = runpy.run_path(str(script))["main"]
    gold = tmp_path / "gold"
    gold.mkdir()
    fixture = sorted((EVAL_DIR / "gold").glob("*.json"))[0]
    (gold / fixture.name).write_bytes(fixture.read_bytes())
    return main


@pytest.mark.parametrize("existing", ["both", "baseline", "neither"])
@pytest.mark.parametrize("failure", ["write", "baseline.json", "results.json"])
def test_failed_baseline_save_preserves_previous_outputs(evaluation_cli, tmp_path, monkeypatch, existing, failure):
    if existing != "neither":
        assert evaluation_cli(["--update-baseline"]) == 0
    if existing == "baseline":
        (tmp_path / "results.json").unlink()
    elif existing == "both":
        (tmp_path / "results.json").write_text("{}")
    before = {p.name: p.read_bytes() for p in tmp_path.glob("*.json")}
    write, replace = Path.write_text, Path.replace

    def short_write(path, data, **kwargs):
        if path.name == "baseline.json":
            write(path, data[:7])
            raise OSError("disk full")
        return write(path, data, **kwargs)

    def fail_replace(path, target):
        if target == tmp_path / failure:
            raise OSError("rename failed")
        return replace(path, target)

    if failure == "write":
        monkeypatch.setattr(Path, "write_text", short_write)
    else:
        monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(SystemExit) as exc:
        evaluation_cli(["--update-baseline"])
    assert exc.value.code == 2
    assert {p.name: p.read_bytes() for p in tmp_path.glob("*.json")} == before
    assert {p.name for p in tmp_path.iterdir()} == {"gold", "run_eval.py", *before}


def test_evaluation_cli_requires_explicit_baseline_creation(evaluation_cli, tmp_path):
    with pytest.raises(SystemExit) as exc:
        evaluation_cli([])
    assert exc.value.code == 2 and not (tmp_path / "results.json").exists()
    assert evaluation_cli(["--update-baseline"]) == 0
    assert evaluation_cli([]) == 0
    assert evaluation_cli(["--update-baseline"]) == 0


@pytest.mark.parametrize("value", [False, 0, True])
def test_baseline_update_protects_non_null_labels(evaluation_cli, tmp_path, value):
    path = tmp_path / "gold/fr-amf-001.json"
    case = json.loads(path.read_text())
    case["normalized"]["closely_associated"] = value
    path.write_text(json.dumps(case))
    assert evaluation_cli(["--update-baseline"]) == 0
    files = [tmp_path / name for name in ("baseline.json", "results.json")]
    before = [file.read_bytes() for file in files]
    case["normalized"]["closely_associated"] = None
    path.write_text(json.dumps(case))
    with pytest.raises(SystemExit) as exc:
        evaluation_cli(["--update-baseline"])
    assert exc.value.code == 2
    assert [file.read_bytes() for file in files] == before


def test_baseline_tracks_which_transaction_has_the_label(evaluation_cli, tmp_path):
    path = tmp_path / "gold/fr-amf-001.json"
    case = json.loads(path.read_text())
    first = case["labels"]["transactions"][0]
    second = dict(first, venue=None)
    case["labels"]["transactions"].append(second)
    path.write_text(json.dumps(case))
    assert evaluation_cli(["--update-baseline"]) == 0

    # A value correction preserves coverage. Moving it to another transaction
    # preserves the count and aggregate field name but changes the scored path.
    first["venue"] = "Corrected venue"
    path.write_text(json.dumps(case))
    assert evaluation_cli(["--update-baseline"]) == 0
    files = [tmp_path / name for name in ("baseline.json", "results.json")]
    before = [file.read_bytes() for file in files]
    first["venue"], second["venue"] = second["venue"], first["venue"]
    path.write_text(json.dumps(case))
    with pytest.raises(SystemExit) as exc:
        evaluation_cli(["--update-baseline"])
    assert exc.value.code == 2
    assert [file.read_bytes() for file in files] == before


def test_baseline_update_allows_new_filings(evaluation_cli, tmp_path):
    assert evaluation_cli(["--update-baseline"]) == 0
    second = "fr-amf-002.json"
    (tmp_path / "gold" / second).write_bytes((EVAL_DIR / "gold" / second).read_bytes())
    assert evaluation_cli(["--update-baseline"]) == 0
    baseline = load_baseline(tmp_path / "baseline.json")
    assert baseline["filings"] == ["fr-amf-001", "fr-amf-002"]
    assert baseline["label_coverage_sha256"] == label_coverage(load_gold(tmp_path / "gold"))


@pytest.mark.parametrize("problem", ["empty", "malformed", "labels", "surrogate"])
def test_invalid_gold_is_a_cli_input_error(evaluation_cli, tmp_path, capsys, problem):
    assert evaluation_cli(["--update-baseline"]) == 0
    files = [tmp_path / name for name in ("baseline.json", "results.json")]
    before = [file.read_bytes() for file in files]
    path = tmp_path / "gold/fr-amf-001.json"
    if problem == "empty":
        path.unlink()
    elif problem == "malformed":
        path.write_text("{")
    else:
        case = json.loads(path.read_text())
        if problem == "surrogate":
            case["text"] += "private-example\ud800"
        else:
            case["labels"]["transactions"] = "private-example"
        path.write_text(json.dumps(case))
    with pytest.raises(SystemExit) as exc:
        evaluation_cli(["--update-baseline"])
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "Cannot load gold" in error and "private-example" not in error
    assert [file.read_bytes() for file in files] == before


def test_gold_accepts_a_paired_surrogate_escape(evaluation_cli, tmp_path):
    path = tmp_path / "gold/fr-amf-001.json"
    case = json.loads(path.read_text())
    case["text"] += " \U0001f4c8"
    path.write_text(json.dumps(case, ensure_ascii=True))
    assert load_gold(path.parent)[0].text == case["text"]


def test_evaluation_cli_prints_each_extractors_own_metrics(evaluation_cli, tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(evaluation_cli.__globals__, "provider_from_env", lambda: FakeProvider([llm_answer()]))
    assert evaluation_cli(["--update-baseline", "--llm"]) == 0
    results = json.loads((tmp_path / "results.json").read_text())
    assert results["llm"]["micro"] != results["deterministic"]["micro"]
    sections = capsys.readouterr().out.split("## LLM fallback")
    for section, key in zip(sections, ("deterministic", "llm"), strict=True):
        for metric, value in results[key]["micro"].items():
            assert f"micro {metric} **{value:.4f}**" in section


def test_evaluation_cli_preserves_full_baseline_on_partial_update(evaluation_cli, tmp_path):
    baseline = tmp_path / "baseline.json"
    baseline.write_bytes((EVAL_DIR / baseline.name).read_bytes())
    results = tmp_path / "results.json"
    results.write_text("previous run")
    with pytest.raises(SystemExit) as exc:
        evaluation_cli(["--update-baseline"])
    assert exc.value.code == 2
    assert baseline.read_bytes() == (EVAL_DIR / baseline.name).read_bytes()
    assert results.read_text() == "previous run"


@pytest.mark.parametrize("raw", [
    '{"fields": {}}',
    '{"fields":{"issuer_lei":{"precision":1,"precision":0,"recall":1}}}',
    '{"fields":{"issuer_lei":{"precision":1}}}',
    *[json.dumps({"fields": {"issuer_lei": {"precision": v, "recall": 1}}})
      for v in (float("nan"), -0.1, 1.1, True, None)],
])
def test_evaluation_cli_checks_floors_before_replacing_results(evaluation_cli, tmp_path, raw):
    (tmp_path / "baseline.json").write_text(raw)
    results = tmp_path / "results.json"
    results.write_text("previous run")
    with pytest.raises(SystemExit) as exc:
        evaluation_cli([])
    assert exc.value.code == 2
    assert results.read_text() == "previous run"


def test_deterministic_parser_meets_the_evaluation_gate():
    """CI gate (docs/decisions/0003): field-level precision and recall on the hand-verified gold set."""
    gold = load_gold(EVAL_DIR / "gold")
    report = score([(case, parse_template(case.text)) for case in gold], normalize=normalized_view)
    baseline = load_baseline(EVAL_DIR / "baseline.json")
    assert baseline["label_coverage_sha256"] == label_coverage(gold)
    assert baseline["filings"] == sorted(case.id for case in gold)
    assert report.micro_precision >= 0.99 and report.micro_recall >= 0.99, report.summary()
    for name, floor in baseline["fields"].items():
        assert name in report.fields, f"{name} missing from evaluation"
        field = report.fields[name]
        assert field.precision >= floor["precision"] - 1e-9, f"{name} precision regressed"
        assert field.recall >= floor["recall"] - 1e-9, f"{name} recall regressed"


@pytest.mark.network
def test_live_listing_and_documents_parse(tmp_path):
    end = date.today()
    report = ingest(FranceAMFPDMR(extractor=None), Lake(tmp_path), date.fromordinal(end.toordinal() - 3), end)
    assert report.documents >= 1
    con = Lake(tmp_path).connect()
    rows, missing_dates = con.execute(
        "SELECT count(*), count(*) FILTER (WHERE transaction_date IS NULL) FROM insider_transactions").fetchone()
    assert rows >= 1 and missing_dates == 0


def test_baseline_refresh_checks_unchanged_coverage_once(evaluation_cli, tmp_path, monkeypatch):
    visits = []

    def track(cases):
        batch = list(cases)
        visits.append(len(batch))
        return label_coverage(batch)

    monkeypatch.setitem(evaluation_cli.__globals__, "label_coverage", track)
    assert evaluation_cli(["--update-baseline"]) == 0
    before = load_baseline(tmp_path / "baseline.json")
    visits.clear()
    assert evaluation_cli(["--update-baseline"]) == 0
    assert visits == [1]
    assert load_baseline(tmp_path / "baseline.json") == before


def test_failed_rollback_retains_the_previous_report(evaluation_cli, tmp_path, monkeypatch, capsys):
    assert evaluation_cli(["--update-baseline"]) == 0
    baseline = (tmp_path / "baseline.json").read_bytes()
    (tmp_path / "results.json").write_text("previous report")
    replace = Path.replace

    def fail_twice(path, target):
        if path.name in {"baseline.json", "previous.json"}:
            raise OSError("rename failed")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_twice)
    with pytest.raises(SystemExit) as exc:
        evaluation_cli(["--update-baseline"])
    assert exc.value.code == 2
    assert (tmp_path / "baseline.json").read_bytes() == baseline
    backup, = tmp_path.glob("*/previous.json")
    assert backup.read_text() == "previous report"
    error = capsys.readouterr().err
    assert "Baseline save and rollback failed" in error
    assert str(backup.relative_to(tmp_path)) in error
    report = tmp_path / "results.json"
    assert "deterministic" in json.loads(report.read_bytes())

    # After the filesystem recovers, restore a copy and retain the evidence.
    restored = tmp_path / "restored.json"
    restored.write_bytes(backup.read_bytes())
    restored.replace(report)
    assert report.read_bytes() == backup.read_bytes()
    assert (tmp_path / "baseline.json").read_bytes() == baseline


@pytest.mark.parametrize("filename", ["baseline.json", "gold/fr-amf-001.json"])
def test_evaluation_cli_reports_excessive_json_nesting(evaluation_cli, tmp_path, filename, capsys):
    assert evaluation_cli(["--update-baseline"]) == 0
    depth = 10_000
    (tmp_path / filename).write_text("[" * depth + '"private-example"' + "]" * depth)
    before = {p.name: p.read_bytes() for p in tmp_path.glob("*.json")}
    with pytest.raises(SystemExit) as exc:
        evaluation_cli(["--update-baseline"])
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "Cannot" in error and "private-example" not in error
    assert {p.name: p.read_bytes() for p in tmp_path.glob("*.json")} == before


@pytest.mark.parametrize("raw", [
    '{"fields":{"private-example":{},"private-example":{}}}',
    '{"fields":{"private-example":{"precision":2,"recall":1}}}',
])
def test_baseline_diagnostics_do_not_echo_input_fields(evaluation_cli, tmp_path, capsys, raw):
    (tmp_path / "baseline.json").write_text(raw)
    with pytest.raises(SystemExit) as exc:
        evaluation_cli([])
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "Cannot read baseline.json" in error and "private-example" not in error
    assert not (tmp_path / "results.json").exists()


def test_regression_summary_counts_missing_fields_without_echoing_baseline_keys(evaluation_cli, tmp_path, capsys):
    fields = {name: {"precision": 1, "recall": 1} for name in ("private-example", "second\nline")}
    (tmp_path / "baseline.json").write_text(json.dumps({"fields": fields}))
    assert evaluation_cli([]) == 1
    output = capsys.readouterr()
    assert output.err == "Baseline fields missing from the report: 2\n"
    assert all(name not in output.out for name in fields)
    assert (tmp_path / "results.json").is_file()


def test_failed_rollback_without_previous_report_identifies_unaccepted_results(
    evaluation_cli, tmp_path, monkeypatch, capsys
):
    assert evaluation_cli(["--update-baseline"]) == 0
    baseline = tmp_path / "baseline.json"
    accepted = baseline.read_bytes()
    report = tmp_path / "results.json"
    report.unlink()
    replace, unlink = Path.replace, Path.unlink

    def fail_baseline(path, target):
        if target == baseline:
            raise OSError("rename failed")
        return replace(path, target)

    def fail_cleanup(path, *args, **kwargs):
        if path == report:
            raise OSError("cleanup failed")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_baseline)
        patch.setattr(Path, "unlink", fail_cleanup)
        with pytest.raises(SystemExit) as exc:
            evaluation_cli(["--update-baseline"])
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "Baseline save and rollback failed" in error
    assert "Remove the unaccepted results.json" in error
    assert baseline.read_bytes() == accepted
    assert "deterministic" in json.loads(report.read_bytes())
    assert not list(tmp_path.glob(".amf-save-*"))
    report.unlink()
    assert evaluation_cli([]) == 0
    assert report.is_file() and baseline.read_bytes() == accepted


@pytest.mark.parametrize("target", ["normalized", "id"])
@pytest.mark.parametrize("name", ["line\nprivate-example", "x|private-example", "x`private-example",
                                  "private-example\x1b", "private-example\ud800"])
def test_report_names_cannot_break_evaluation_output(evaluation_cli, tmp_path, capsys, target, name):
    path = tmp_path / "gold/fr-amf-001.json"
    case = json.loads(path.read_text())
    if target == "id":
        case["id"] = name
        case["normalized"]["extra"] = True  # Force a mismatch in the report.
    else:
        case["normalized"][name] = True
    path.write_text(json.dumps(case))
    with pytest.raises(SystemExit) as exc:
        evaluation_cli(["--update-baseline"])
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert "Cannot load gold" in output.err
    assert "private-example" not in output.out + output.err
    assert not (tmp_path / "baseline.json").exists()
    assert not (tmp_path / "results.json").exists()


def test_staging_cleanup_warning_preserves_evaluation_exit_status(evaluation_cli, tmp_path, monkeypatch, capsys):
    import shutil

    def fail_cleanup(path):
        assert path.parent == tmp_path and path.name.startswith(".amf-save-")
        raise OSError("private-example")

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", fail_cleanup)
        assert evaluation_cli(["--update-baseline"]) == 0
        baseline = tmp_path / "baseline.json"
        saved = json.loads(baseline.read_bytes())
        assert saved["fields"] and "deterministic" in json.loads((tmp_path / "results.json").read_bytes())
        saved["fields"]["missing"] = {"precision": 1, "recall": 1}
        baseline.write_text(json.dumps(saved))
        assert evaluation_cli([]) == 1
    error = capsys.readouterr().err
    assert error.count("Could not remove staging directory .amf-save-") == 2
    assert "Baseline fields missing from the report: 1" in error
    assert "private-example" not in error


def test_comparison_distinguishes_changed_filings_from_changed_labels(evaluation_cli, tmp_path, capsys):
    assert evaluation_cli(["--update-baseline"]) == 0
    assert evaluation_cli([]) == 0
    assert "coverage" not in capsys.readouterr().err
    baseline = tmp_path / "baseline.json"
    original = baseline.read_bytes()
    path = tmp_path / "gold/fr-amf-001.json"
    case = json.loads(path.read_text())
    case["id"] = "replacement-example"
    path.write_text(json.dumps(case))
    assert evaluation_cli([]) == 0
    error = capsys.readouterr().err
    assert "Filing coverage differs (1 missing, 1 added)" in error
    assert "replacement-example" not in error
    case["id"] = "fr-amf-001"
    case["normalized"]["extra"] = True
    path.write_text(json.dumps(case))
    assert evaluation_cli([]) == 0
    assert "Label coverage differs" in capsys.readouterr().err
    assert baseline.read_bytes() == original


@pytest.mark.parametrize("venue, on_venue", [
    ("Hors d'une plateforme de négociation", False),
    ("Hors d’une plate-forme de négociation", False),
    ("Hors du marché réglementé", False),
    ("Hors de tout marché", False),
    ("Off-venue", False),
    ("Outside a trading venue", False),
    ("Outsider Exchange", True),
    ("MTF hors Dark Pools", True),
])
def test_explicit_off_venue_wording_respects_word_boundaries(ctx, venue, on_venue):
    (record,) = parse(amf_text(transactions=[tx(venue=venue)]), ctx)
    assert record.on_venue is on_venue


@pytest.mark.parametrize("wording, legal", [
    ("personne morale, étroitement liée à", True),
    ("personne physique, liée à", False),
    ("legal person, closely associated with", True),
    ("natural person, closely associated with", False),
])
def test_comma_after_notifier_type_keeps_the_manager_identity(ctx, wording, legal):
    name = "EXEMPLE PARTICIPATIONS" if legal else "Dominique Exemple"
    text = amf_text(declarant=f"{name} {wording} Camille Exemple, Administrateur")
    extracted = parse_template(text)
    assert extracted.declarant_name == name
    assert extracted.declarant_is_legal_entity is legal
    assert extracted.linked_pdmr_name == "Camille Exemple"
    (record,) = parse(text, ctx)
    (manager,) = parse(amf_text(declarant="Camille Exemple, Administrateur"), ctx)
    assert record.pdmr_id == manager.pdmr_id and record.closely_associated
    assert record.notifier_name == (name if legal else None)
    assert "dominique" not in record.model_dump_json().casefold()


@pytest.mark.parametrize("answer", [
    '{"price": 7, "price": 70}',
    'Here it is: {"lines": [{"volume": 5, "volume": 50}]}',
    '```json\n{"is_amendment": true, "is_amendment": false}\n```',
    '[{"price": 7}]',
    '{"price": NaN}',
    '{"price": 1e500}',
    r'{"name": "\ud800"}',
    r'{"\udc00": 0}',
    '{"x":' + '[' * 5000 + '0' + ']' * 5000 + '}',
    '{"volume":' + '9' * 5000 + '}',
])
def test_provider_rejects_ambiguous_or_unreadable_json(answer):
    with pytest.raises(ProviderError):
        parse_json_object(answer)


@pytest.mark.parametrize("bad_response", [
    b'null', b'[]', b'{"message":null}', b'{"message":{"content":[]}}',
    pytest.param(b'{"message":{"content":"{}", "content":' +
                 json.dumps(json.dumps(llm_answer(issuer_name="Wrong issuer"))).encode() + b'}}', id="duplicate"),
])
def test_ollama_retries_an_invalid_chat_envelope(monkeypatch, bad_response):
    replies = [bad_response, json.dumps({"message": {"content": json.dumps(llm_answer())}}).encode()]

    def fake_post(url, **kwargs):
        return httpx.Response(200, content=replies.pop(0), request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    result = LLMExtractor(OllamaProvider(host="http://unused")).extract("fixture")
    assert result.filing.issuer_name == "EXEMPLE INDUSTRIES"
    assert not replies


@pytest.mark.parametrize("metadata", [
    {"done": False}, {"done": 1}, {"done": True, "done_reason": "length"}, {"error": "interrupted"},
])
def test_ollama_retries_an_incomplete_but_parseable_filing(monkeypatch, metadata):
    replies = [
        {**metadata, "message": {"content": json.dumps(llm_answer(issuer_name="Partial issuer"))}},
        {"done": True, "done_reason": "stop", "message": {"content": json.dumps(llm_answer())}},
    ]

    def fake_post(url, **kwargs):
        return httpx.Response(200, json=replies.pop(0), request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    result = LLMExtractor(OllamaProvider(host="http://unused")).extract("fixture")
    assert result.filing.issuer_name == "EXEMPLE INDUSTRIES"
    assert not replies


@pytest.mark.parametrize(("field", "value"), [
    ("transaction_date", 0), ("transaction_date", "0"), ("transaction_date", "2026-10-16T00:00:00Z"),
    ("is_amendment", 1), ("declarant_is_legal_entity", "no"), ("linked_to_share_option_programme", 0),
])
def test_extraction_retries_coerced_dates_and_flags(field, value):
    invalid = llm_answer(issuer_name="Invalid types")
    target = invalid if field in invalid else invalid["transactions"][0]
    target[field] = value
    valid = llm_answer(declarant_is_legal_entity=None)
    valid["transactions"][0]["linked_to_share_option_programme"] = None
    provider = FakeProvider([invalid, valid])
    filing = LLMExtractor(provider).extract("fixture").filing
    assert not provider.answers
    assert filing.is_amendment is False and filing.declarant_is_legal_entity is None
    assert filing.transactions[0].transaction_date == date(2026, 10, 16)
    assert filing.transactions[0].linked_to_share_option_programme is None


@pytest.mark.parametrize("answer", [
    '```json\n{"price": 7}\n```\nCorrection: {"price": 70}',
    '{"price": 7}\n```json\n{"price": 70}\n```',
    '```json\n{"price": 7}\n```\n```json\n{"price": 70}\n```',
    'Filing: [{"price": 7}] End.',
])
def test_wrapped_answer_cannot_hide_a_second_object_or_an_array(answer):
    with pytest.raises(ProviderError):
        parse_json_object(answer)


@pytest.mark.parametrize("fields", [
    {"role": "user"}, {"role": "tool"}, {"tool_calls": [{"function": {"name": "lookup"}}]}, {"tool_calls": {}},
])
def test_ollama_retries_non_answer_messages_with_valid_filing_text(monkeypatch, fields):
    messages = [
        {**fields, "content": json.dumps(llm_answer(issuer_name="Wrong sender"))},
        {"role": "assistant", "tool_calls": [], "content": json.dumps(llm_answer())},
    ]

    def fake_post(url, **kwargs):
        return httpx.Response(200, json={"message": messages.pop(0)}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    result = LLMExtractor(OllamaProvider(host="http://unused")).extract("fixture")
    assert result.filing.issuer_name == "EXEMPLE INDUSTRIES"
    assert not messages


@pytest.mark.parametrize("wrapper", [
    'Filing: [null, {"price": 7}, false] End.',
    'Result: [[0], {"price": 7}, [1]].',
    '```json\n[1, {"price": 7}, 2]\n```',
])
def test_prose_cannot_promote_an_array_member_to_a_filing(wrapper):
    with pytest.raises(ProviderError):
        parse_json_object(wrapper)
    assert parse_json_object('Source [1]: {"lines": [1, 2]} [2]') == {"lines": [1, 2]}


@pytest.mark.parametrize("missing", ["stop_reason", "content", "block", "text"])
def test_anthropic_reports_malformed_envelopes_as_provider_errors(anthropic_reply, missing):
    from types import SimpleNamespace

    provider, message, _ = anthropic_reply
    if missing == "stop_reason":
        del message.stop_reason
    elif missing == "content":
        message.content = None
    elif missing == "block":
        message.content.append(None)
    else:
        message.content.append(SimpleNamespace(type="text"))
    with pytest.raises(ProviderError):
        provider.complete_json("system", "document", {})


@pytest.mark.parametrize("reported", ["other", "local:large", "local:latest:latest", None, 1])
def test_ollama_retries_filings_from_an_unexpected_model(monkeypatch, reported):
    replies = [
        {"model": reported, "message": {"content": json.dumps(llm_answer(issuer_name="Wrong model"))}},
        {"model": "local:latest", "message": {"content": json.dumps(llm_answer())}},
    ]

    def fake_post(url, **kwargs):
        return httpx.Response(200, json=replies.pop(0), request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    result = LLMExtractor(OllamaProvider(model="local", host="http://unused")).extract("fixture")
    assert result.filing.issuer_name == "EXEMPLE INDUSTRIES"
    assert not replies


def test_anthropic_fallback_provenance_belongs_to_the_successful_message(anthropic_reply):
    provider, message, _ = anthropic_reply
    extractor = LLMExtractor(provider)
    message.content[0].text = json.dumps(llm_answer())
    message.model = "claude-fixture-fallback"
    result = extractor.extract("fixture")
    assert result.parser == "llm:claude-fixture-fallback@fr-amf-1"
    assert extractor.parser_id == "llm:claude-opus-5-5@fr-amf-1"
    del message.model
    assert extractor.extract("fixture").parser == "llm:unreported@fr-amf-1"
    assert result.parser == "llm:claude-fixture-fallback@fr-amf-1"


@pytest.mark.parametrize("model", ["", "model@other", "two\nlines", 12])
def test_anthropic_rejects_malformed_provenance(anthropic_reply, model):
    provider, message, _ = anthropic_reply
    message.model = model
    with pytest.raises(ProviderError):
        provider.complete_json("system", "document", {})


def test_empty_provider_error_still_allows_the_next_attempt():
    provider = FakeProvider([ProviderError(), llm_answer()])
    assert LLMExtractor(provider).extract("fixture").filing.issuer_name == "EXEMPLE INDUSTRIES"
    assert len(provider.prompts) == 2


def test_unknown_stop_reason_cannot_echo_document_text_in_failure_logs(anthropic_reply):
    provider, message, _ = anthropic_reply
    message.stop_reason = "unexpected fixture text"
    with pytest.raises(ExtractionError) as failure:
        LLMExtractor(provider).extract("fixture")
    assert "unexpected fixture text" not in str(failure.value)
    assert "unknown stop reason" in str(failure.value)


def test_bronze_replay_keeps_each_reported_parser_and_rejects_conflicting_labels(tmp_path, ctx, anthropic_reply):
    from dataclasses import replace

    provider, message, _ = anthropic_reply
    connector = FranceAMFPDMR(http=object(), extractor=LLMExtractor(provider))
    lake = Lake(tmp_path)
    message.content[0].text = json.dumps(llm_answer())
    message.model = "claude-fixture-fallback"
    for number in ("2026DD0000001", "2026DD0000002"):
        pdf = doc_of(amf_text(numero=number), numero=number)
        extraction = connector._llm_fallback(pdf, "fixture")
        assert extraction is not None
        lake.write_bronze(extraction)
        if number == "2026DD0000001":
            del message.model

    replay = FranceAMFPDMR(http=object(), extractor=None)
    entries = list(lake.bronze_manifest(connector.name))
    docs = [lake.read_bronze(entry) for entry in reversed(entries)]
    assert [r.parser for doc in docs for r in replay.parse(doc, ctx)] == [
        "llm:unreported@fr-amf-1", "llm:claude-fixture-fallback@fr-amf-1",
    ]
    mislabeled = replace(docs[0], meta={**docs[0].meta, "parser": docs[1].meta["parser"]})
    with pytest.raises(ValueError, match="parser"):
        list(replay.parse(mislabeled, ctx))
    # Older manifest entries may omit the redundant label.
    legacy = replace(docs[0], meta={k: v for k, v in docs[0].meta.items() if k != "parser"})
    assert [r.parser for r in replay.parse(legacy, ctx)] == ["llm:unreported@fr-amf-1"]
    for invalid in (" ", None, 1):
        content = json.dumps({**json.loads(legacy.content), "parser": invalid}).encode()
        with pytest.raises(ValueError, match="parser"):
            list(replay.parse(replace(legacy, content=content), ctx))


@pytest.mark.parametrize("duplicate", ["parser", "issuer_name"])
def test_bronze_replay_rejects_duplicate_extraction_fields(ctx, duplicate):
    from dataclasses import replace

    connector = FranceAMFPDMR(http=object(), extractor=LLMExtractor(FakeProvider([llm_answer()])))
    doc = connector._llm_fallback(doc_of(amf_text()), "fixture")
    assert doc is not None
    # The final occurrence still matches the manifest and passes schema validation.
    field = json.dumps(duplicate).encode()
    ambiguous = doc.content.replace(field + b":", field + b': "other", ' + field + b":", 1)
    assert ambiguous != doc.content
    with pytest.raises(ValueError, match="Duplicate"):
        list(connector.parse(replace(doc, content=ambiguous), ctx))


@pytest.mark.parametrize("damage", ["missing", "invalid"])
def test_bronze_replay_reports_invalid_filings_without_echoing_input(ctx, damage):
    from dataclasses import replace
    from traceback import format_exception

    connector = FranceAMFPDMR(http=object(), extractor=LLMExtractor(FakeProvider([llm_answer()])))
    doc = connector._llm_fallback(doc_of(amf_text()), "fixture")
    assert doc is not None
    body = json.loads(doc.content)
    if damage == "missing":
        del body["filing"]
    else:
        body["filing"]["declarant_name"] = {"raw": "private-fixture-marker"}
    with pytest.raises(ValueError, match="Invalid AMF extraction filing") as error:
        list(connector.parse(replace(doc, content=json.dumps(body).encode()), ctx))
    assert "private-fixture-marker" not in "".join(format_exception(error.value))


@pytest.mark.parametrize("error", [ProviderError, RuntimeError])
def test_llm_fallback_logs_failure_without_provider_text(caplog, error):
    provider = FakeProvider([error("private-fixture-marker")])
    connector = FranceAMFPDMR(http=object(), extractor=LLMExtractor(provider, attempts=1))
    doc = doc_of(amf_text())
    assert connector._llm_fallback(doc, "fixture") is None
    assert len(provider.prompts) == 1
    assert "LLM fallback failed" in caplog.text
    assert doc.meta["numero"] in caplog.text
    assert "private-fixture-marker" not in caplog.text
