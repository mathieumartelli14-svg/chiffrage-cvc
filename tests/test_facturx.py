"""Facture électronique (Factur-X, profil BASIC) : le XML CII est bien formé et
valide XSD (la lib facturx valide à l'intégration), et le PDF/A-3 contient la
pièce jointe factur-x.xml.
"""
import json
from io import BytesIO

import pytest

ENT = {"raison_sociale": "CMT Génie Climatique", "adresse": "10 rue des Alpes\n13100 Aix",
       "siret": "12345678900011", "tva_intra": "FR12345678900"}

REC = {"numero": "F2026-001", "numero_devis": "D2026-050", "date_facture": "2026-12-10",
       "client_nom": "Client Test SARL", "client_adresse": "5 av Mistral\n13090 Aix",
       "lignes_json": json.dumps([
           {"designation": "Pose **PAC** air/eau", "unite": "u", "quantite": 1, "prix_unitaire": 800.0},
           {"designation": "Gaines isolées", "unite": "m²", "quantite": 20, "prix_unitaire": 10.0}]),
       "marge_pct": 0, "tva_pct": 20.0, "remise_type": "%", "remise_valeur": 0,
       "type_facture": "totale", "acompte_pct": 0, "acompte_verse": 0, "mise_en_forme": None}


def test_xml_cii_bien_forme(mod):
    xml = mod.generer_xml_cii_facture(ENT, REC)
    from lxml import etree
    root = etree.fromstring(xml)           # bien formé
    txt = xml.decode("utf-8")
    assert "urn:factur-x.eu:1p0:basic" in txt          # profil BASIC
    assert "<ram:GrandTotalAmount>1200.00</ram:GrandTotalAmount>" in txt
    assert "schemeID=\"0002\">12345678900011" in txt    # SIRET vendeur
    # le balisage de mise en forme ne doit pas fuiter dans le XML
    assert "**PAC**" not in txt and "PAC" in txt


def test_facturx_pdf_valide_et_xml_extractible(mod):
    if not mod._FACTURX_OK:
        pytest.skip("lib facturx absente")
    out = mod.generer_facturx_facture(ENT, REC)
    assert out[:5] == b"%PDF-"
    from facturx import get_facturx_xml_from_pdf
    nom, xml = get_facturx_xml_from_pdf(BytesIO(out))
    assert nom == "factur-x.xml"
    assert b"CrossIndustryInvoice" in xml


def test_facturx_pret_exige_identite_vendeur(mod):
    if not mod._FACTURX_OK:
        pytest.skip("lib facturx absente")
    assert mod._facturx_pret(ENT) is True
    assert mod._facturx_pret({"raison_sociale": "X"}) is False   # ni SIRET ni TVA
