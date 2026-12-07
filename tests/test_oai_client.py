"""OAI-client: paginering met resumptionToken, completeListSize, fouten en schoonmaken van de XML."""
import xml.etree.ElementTree as ET

import pytest

import oai_client

NS = 'http://www.openarchives.org/OAI/2.0/'


def _page(ids, token='', size=5):
    records = ''.join(f'<record><header><identifier>t:{i}</identifier><datestamp>2026-01-01T00:00:00Z</datestamp>'
                      f'</header><metadata><oai_dc:dc xmlns:oai_dc="http://www.openarchives.org/OAI/2.0/oai_dc/" '
                      f'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>{i}</dc:title></oai_dc:dc></metadata></record>'
                      for i in ids)
    return ET.fromstring(f'<OAI-PMH xmlns="{NS}"><ListRecords>{records}'
                         f'<resumptionToken completeListSize="{size}">{token}</resumptionToken></ListRecords></OAI-PMH>')


def test_pagineert_met_resumptiontoken_en_onthoudt_completelistsize(monkeypatch):
    pages = [_page([1, 2, 3], 'volgende'), _page([4, 5], '')]
    urls = []

    def fake(url, retries=5, backoff=2.0):
        urls.append(url)
        return pages[len(urls) - 1]
    monkeypatch.setattr(oai_client, 'fetch_and_parse', fake)
    state = {}
    records = list(oai_client.iter_records('http://x/key/abc/', 'tenant:rce:search_s_entity_type:photos', 'oai_dc',
                                           state, sleep_between=0))
    assert [h['identifier'] for h, _ in records] == ['t:1', 't:2', 't:3', 't:4', 't:5']
    assert state == {'seen': 5, 'complete_list_size': 5}
    assert 'set=tenant%3Arce%3Asearch_s_entity_type%3Aphotos' in urls[0]
    # een vervolgverzoek bevat alleen verb en resumptionToken
    assert urls[1].endswith('?verb=ListRecords&resumptionToken=volgende')


def test_max_records_stopt_vroeg(monkeypatch):
    monkeypatch.setattr(oai_client, 'fetch_and_parse', lambda *a, **k: _page([1, 2, 3], 'volgende'))
    records = list(oai_client.iter_records('http://x/', 's', 'oai_dc', {}, sleep_between=0, max_records=2))
    assert len(records) == 2


def test_noRecordsMatch_is_een_lege_set(monkeypatch):
    root = ET.fromstring(f'<OAI-PMH xmlns="{NS}"><error code="noRecordsMatch"/></OAI-PMH>')
    monkeypatch.setattr(oai_client, 'fetch_and_parse', lambda *a, **k: root)
    assert list(oai_client.iter_records('http://x/', 's', 'oai_dc', {}, sleep_between=0)) == []


def test_andere_oai_fout_gooit_een_uitzondering(monkeypatch):
    root = ET.fromstring(f'<OAI-PMH xmlns="{NS}"><error code="badArgument">kapot</error></OAI-PMH>')
    monkeypatch.setattr(oai_client, 'fetch_and_parse', lambda *a, **k: root)
    with pytest.raises(oai_client.OaiError):
        list(oai_client.iter_records('http://x/', 's', 'oai_dc', {}, sleep_between=0))


def test_verwijderd_record_wordt_gemeld(monkeypatch):
    root = ET.fromstring(f'<OAI-PMH xmlns="{NS}"><ListRecords><record><header status="deleted"><identifier>t:1</identifier>'
                         f'<datestamp>2026-01-01T00:00:00Z</datestamp></header></record></ListRecords></OAI-PMH>')
    monkeypatch.setattr(oai_client, 'fetch_and_parse', lambda *a, **k: root)
    (header, element), = oai_client.iter_records('http://x/', 's', 'oai_dc', {}, sleep_between=0)
    assert header['deleted'] and element is None


def test_losse_ampersand_en_stuurtekens_worden_hersteld(monkeypatch):
    xml = ('<?xml version="1.0"?><OAI-PMH xmlns="%s"><ListRecords><record><header><identifier>t:1</identifier></header>'
           '<metadata><d>Adlib priref F&D 1\x0b</d></metadata></record></ListRecords></OAI-PMH>' % NS)
    monkeypatch.setattr(oai_client, '_open', lambda *a, **k: xml.encode('utf-8'))
    root = oai_client.fetch_and_parse('http://x/')
    assert root.find(f'.//{{{NS}}}d').text == 'Adlib priref F&D 1'


def test_redact():
    assert oai_client.redact('https://h/api/oai/rce/key/geheim/?verb=x') == 'https://h/api/oai/rce/key/***/?verb=x'


def test_403_wacht_langer_en_slaagt_daarna_zonder_de_sleutel_te_loggen(monkeypatch, caplog):
    import io
    import urllib.error

    calls, waits = [], []

    class Antwoord:
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'<ok/>'

    def fake_urlopen(req, timeout=0):
        calls.append(req.full_url)
        if len(calls) <= 2:
            raise urllib.error.HTTPError(req.full_url, 403, 'Forbidden', {'Server': 'cloudflare'}, io.BytesIO(b'Access denied'))
        return Antwoord()

    monkeypatch.setattr(oai_client.urllib.request, 'urlopen', fake_urlopen)
    monkeypatch.setattr(oai_client.time, 'sleep', waits.append)
    with caplog.at_level('WARNING'):
        raw = oai_client._open('https://x/api/oai/rce/key/GEHEIM/?verb=ListRecords', retries=6, backoff=2.0)
    assert raw == b'<ok/>'
    assert waits == [30.0, 60.0]                         # langer dan de 2 en 4 seconden van andere fouten
    assert 'GEHEIM' not in caplog.text
    assert 'cloudflare' in caplog.text and 'Access denied' in caplog.text      # te zien wie de aanvraag weigert


def test_andere_fouten_wachten_kort(monkeypatch):
    import io
    import urllib.error

    waits, n = [], []

    def fake_urlopen(req, timeout=0):
        n.append(1)
        if len(n) == 1:
            raise urllib.error.HTTPError(req.full_url, 500, 'Fout', {}, io.BytesIO(b''))
        raise urllib.error.HTTPError(req.full_url, 404, 'Niet gevonden', {}, io.BytesIO(b'')) if len(n) > 5 else RuntimeError('x')

    monkeypatch.setattr(oai_client.urllib.request, 'urlopen', fake_urlopen)
    monkeypatch.setattr(oai_client.time, 'sleep', waits.append)
    with pytest.raises(Exception):
        oai_client._open('https://x/', retries=2, backoff=2.0)
    assert waits[0] == 2.0
