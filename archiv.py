#!/usr/bin/env python3
"""Řízení archivatoria po částech v úlohách PBS MetaCentra (jen standardní knihovna, Python ≥ 3.9).

    archiv.py rozdel --projekt P --dataset D [--max-gib 2] [--max-pdf 3000]
    archiv.py klient --projekt P --dataset D --archiv-dir A --konec EPOCH [--soubeh-celkem 64 | --soubeh 32] [--procesu 2]
    archiv.py stav   --projekt P --dataset D
    archiv.py stranky --projekt P --dataset D [--casti 1-20,25] [--vlaken 8] [--pdfinfo pdfinfo] [--prepsat]
    archiv.py prehled --projekt P --dataset D [--archiv-dir A [--url URL]]

Vstup P/D, výstupy P/D_ocr a P/D_metadata (zadání autora), pracovní adresář P/zpracovani/D:
casti/cast-NNNN.txt (relativní cesty PDF), cast-NNNN.stranky (stránky PDF, archiv.py stranky), značky cast-NNNN.{ocr-hotovo,metadata-hotovo,pokusy,chyba},
cast-NNNN.{ocr,metadata}-vadne (dokumenty, které ani na třetí pokus neprošly, s důvodem; JSON po řádcích),
zabrání cast-NNNN.zabrano/ (mkdir je atomický i na NFS), stav/<úloha>.json, logy/.
Klient drží nejvýš 2 části naráz: na konci části (volno ≥ 1/4 souběhu) zabere další s volným souběhem.
Hlášení jde i na llm-proxy (POST …/v1/archiv/hlaseni, sekce Klienti na /llm-stav/).
Přehled datasetu (dokumenty a stránky celkem a hotové, P/zpracovani/D/prehled.json) spočítá jeden z klientů
jednou za 15 min a klienti ho posílají na POST …/v1/archiv/prehled (sekce Datasety na /llm-stav/).
Návrh: docs/superpowers/specs/2026-12-18-archivatorium-pbs-design.md (soukromé repo smart-mirror)."""
import argparse
import json
import math
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path, PurePosixPath

MAX_BAJTU = 2 * 1024 ** 3
MAX_PDF = 3000
CERSTVOST_S = 900        # zabrání bez hlášení déle než 15 min převezme jiná úloha
REZERVA_S = 900          # archivatorium dostane SIGTERM 15 min před koncem walltime
CEKANI_NA_UKONCENI_S = 720   # ... a 12 min na dokončení rozpracovaných stránek (částečné .md), pak SIGKILL
MIN_ZBYVA_S = 1800       # krok se nezačne, když zbývá méně než 30 min
HLASENI_S = 60
MAX_POKUSU = 3
# Po posledním pokusu část s nejvýš tímto podílem vadných dokumentů pokračuje bez nich (cast-NNNN.KROK-vadne);
# jinak cast-NNNN.chyba. 20. 12. 2026 blokovalo 1–4 vadné PDF metadata tří částí po 1 500–3 000 dokumentech.
MAX_VADNYCH_PODIL = 0.02
MODEL = 'qwen3.8-27b'
URL = 'https://smart-mirror.iotlab.zcu.cz/v1/'
CHYBA_DOKUMENTU = 'Error processing '
# Limit dotazu archivatoria (patch, ARCHIVATORIUM_LLM_TIMEOUT_S; OpenAI klient: čekání na každý bajt).
# Metadata jdou bez streamu: limit pokrývá frontu proxy (PROXY_FRONTA_S 840 s) i celé generování.
LIMIT_DOTAZU_S = 1500
# Přetížení proxy (429/503, výpadek níže) se nepočítá jako pokus o část: krok se po pauze opakuje, dokud přibývají
# hotová .md; po MAX_PRETIZENI_BEZ_POKROKU opakováních bez nového .md se započte jako běžný pokus.
CEKANI_PRI_PRETIZENI_S = 300
MAX_PRETIZENI_BEZ_POKROKU = 3
# Výpadek proxy (restart, pád, 19. 12. 2026) se počítá stejně: 502/504 z nginx, spojení nebo limit
# bez kódu („transient“ bez HTTP) a utržený stream. HTTP 500 a ostatní 4xx jsou chyby dokumentu.
ZNAKY_PRETIZENI = ('(HTTP 429)', '(HTTP 503)', '(HTTP 502)', '(HTTP 504)', 'ended before completion')
KONEC_SPOJENI = 'failed: transient'


def je_pretizeni(radek: str) -> bool:
    return any(z in radek for z in ZNAKY_PRETIZENI) or radek.rstrip().endswith(KONEC_SPOJENI)
# Překryv částí (dlouhé konce částí, 19. 12. 2026): když běžící část využívá souběh klienta
# z méně než 3/4, klient vedle zabere další část s volným souběhem; nejvýš MAX_CASTI naráz.
MAX_CASTI = 2
KONTROLA_S = 30
# Volná část není, ale jiné úlohy drží živé zabrání: klient neskončí a jednou za CEKANI_NA_CIZI_S zkusí
# části převzít (uvolní je konec walltime, nebo po CERSTVOST_S zabrání spadlé úlohy). Vánoce 2026:
# nové klienty šlo poslat jen předem, části starých se uvolnily až později.
CEKANI_NA_CIZI_S = 300
# Archivatorium (OCR) zapíše po každém dokončeném PDF (úspěch, chyba i zastavení) tento řádek.
ZNACKA_DOKUMENTU = b'OCR cumulative timing:'
# ... a po každé rozpoznané stránce tento (počet stránek klienta v hlášení, tempo na /llm-stav/).
ZNACKA_STRANKY = b'characters of OCR text from model'
PDFINFO_TIMEOUT_S = 120
HLASENI_PROXY_TIMEOUT_S = 5
HLASENI_CHYBA_ZNOVU_S = 600
PREHLED_S = 900           # přehled datasetu starší než 15 min klient přepočítá (jeden naráz, zámek prehled.pocita)
PREHLED_ZNOVU_S = 300     # stejný přehled pošle proxy znovu nejdřív po 5 min (po restartu proxy ho má zpět)
LIMIT_PREHLEDU_S = 600    # výpočet přehledu nejvýš 10 min, pak neúplný
ZAMEK_PREHLEDU_S = 1800   # zámek výpočtu starší než 30 min patří spadlému klientovi


class Chyba(Exception):
    pass


def hlaseni_url(url: str) -> str:
    """Kam posílat hlášení klienta (llm-proxy, sekce Klienti na /llm-stav/; nginx pouští jen /v1/)."""
    return url.rstrip('/') + '/archiv/hlaseni'


hlaseni_url_z = hlaseni_url    # Klient má parametr stejného jména


def prehled_url(hlaseni: str) -> str:
    """Kam posílat přehled datasetu: vedle hlášení (…/v1/archiv/prehled)."""
    return hlaseni.rsplit('/', 1)[0] + '/prehled'


def posli_json(url: str, klic: str, data: dict) -> None:
    """POST JSON s klíčem API (hlášení a přehled pro llm-proxy); chyby jako OSError/ValueError."""
    pozadavek = urllib.request.Request(
        url, data=json.dumps(data, ensure_ascii=False).encode(), method='POST',
        headers={'Authorization': f'Bearer {klic}', 'Content-Type': 'application/json'})
    with urllib.request.urlopen(pozadavek, timeout=HLASENI_PROXY_TIMEOUT_S) as odpoved:
        odpoved.read()


def soubeh_dalsi_casti(rozpocet: int, vyuziti: list, max_casti: int) -> int:
    """Souběh pro další část (0 = nezabírat): bez běžící části celý rozpočet klienta, jinak volný
    souběh, pokud je aspoň 1/4 rozpočtu a běží méně než max_casti částí."""
    if not vyuziti:
        return rozpocet
    volno = rozpocet - sum(vyuziti)
    return volno if len(vyuziti) < max_casti and volno >= max(1, rozpocet // 4) else 0


class Sledovani:
    """Dokončené dokumenty a rozpoznané stránky procesu archivatoria podle jeho logu; čte jen přírůstky
    po celých řádcích (volá ho hlavní vlákno i hlášení, proto zámek)."""

    def __init__(self, log: Path):
        self.log, self.pozice, self.pocet, self.stranek = log, 0, 0, 0
        self._zamek = threading.Lock()

    def _obnov(self) -> None:
        with self._zamek:
            try:
                with open(self.log, 'rb') as f:
                    f.seek(self.pozice)
                    data = f.read()
            except OSError:
                return
            konec = data.rfind(b'\n') + 1
            self.pocet += data[:konec].count(ZNACKA_DOKUMENTU)
            self.stranek += data[:konec].count(ZNACKA_STRANKY)
            self.pozice += konec

    def dokonceno(self) -> int:
        self._obnov()
        return self.pocet

    def rozpoznano_stranek(self) -> int:
        self._obnov()
        return self.stranek


def stranky_pdf(pdfinfo: str, pdf: Path):
    """Počet stránek PDF z pdfinfo (poppler), None když ho nejde zjistit."""
    try:
        r = subprocess.run([pdfinfo, str(pdf)], capture_output=True, text=True, errors='replace',
                           timeout=PDFINFO_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    for radek in r.stdout.splitlines():
        klic, _, hodnota = radek.partition(':')
        if klic.strip() == 'Pages' and hodnota.strip().isdigit():
            return int(hodnota.strip())
    return None


def vyber_casti(text: str):
    """'1-20,25' → {'cast-0001', …}; prázdné → None (všechny)."""
    if not text:
        return None
    casti = set()
    for kus in text.split(','):
        od, _, do = kus.partition('-')
        if not od.isdigit() or (do and not do.isdigit()) or int(od) < 1 or (do and int(do) < int(od)):
            raise ValueError(f'části: {text!r} (např. 1-20,25)')
        casti.update(f'cast-{i:04d}' for i in range(int(od), int(do or od) + 1))
    return casti


def nacti_stranky(soubor: Path) -> dict:
    """cast-NNNN.stranky → {relativní cesta PDF: stránek} (neznámé vynechá); bez souboru {}."""
    try:
        radky = soubor.read_text().splitlines()
    except OSError:
        return {}
    vysledek = {}
    for radek in radky:
        pocet, _, rel = radek.partition('\t')
        if rel and pocet.isdigit():
            vysledek[rel] = int(pocet)
    return vysledek


def spocitej_stranky(projekt: Path, dataset: str, *, pdfinfo: str = 'pdfinfo', vlaken: int = 8,
                     casti=None, prepsat: bool = False) -> list:
    """Pro části bez cast-NNNN.stranky (s prepsat i pro ostatní) spočítá stránky PDF a zapíše je
    (řádky „stránek<TAB>cesta“, -1 neznámé). Vrátí souhrn zpracovaných částí."""
    from concurrent.futures import ThreadPoolExecutor
    adresar = projekt / 'zpracovani' / dataset / 'casti'
    souhrn = []
    for txt in sorted(adresar.glob('cast-*.txt')):
        cil = txt.with_suffix('.stranky')
        if (casti is not None and txt.stem not in casti) or (cil.exists() and not prepsat):
            continue
        t0 = time.monotonic()
        rels = [r for r in txt.read_text().splitlines() if r]
        with ThreadPoolExecutor(max_workers=max(1, vlaken)) as ex:
            pocty = list(ex.map(lambda r: stranky_pdf(pdfinfo, projekt / dataset / r), rels))
        _zapis(cil, ''.join(f'{-1 if n is None else n}\t{r}\n' for r, n in zip(rels, pocty)))
        s = {'cast': txt.stem, 'pdf': len(rels), 'stranek': sum(n for n in pocty if n is not None),
             'neznamych': sum(n is None for n in pocty), 'trvani_s': round(time.monotonic() - t0, 1)}
        print(f"archiv: {s['cast']}: {s['pdf']} PDF, {s['stranek']} stránek, neznámých {s['neznamych']}, "
              f"{s['trvani_s']} s", flush=True)
        souhrn.append(s)
    return souhrn


def prehled(projekt: Path, dataset: str, limit_s: float = LIMIT_PREHLEDU_S) -> dict:
    """Dokumenty a stránky datasetu celkem a hotové po OCR a po metadatech, stav částí.

    Levně: počty ze seznamů částí a cast-NNNN.stranky; část se značkou kroku je v tom kroku celá hotová,
    jinak jedno čtení každého adresáře výstupu (hotové jsou dokumenty s .md). Metadata se u části bez
    ocr-hotovo nehledají (krok metadat začne až po OCR). Stránky jen u částí s .stranky
    (casti_bez_stranek); po limit_s zbytek přeskočí a vrátí neuplne=True."""
    t0 = time.monotonic()
    konec = t0 + limit_s
    casti = projekt / 'zpracovani' / dataset / 'casti'
    vystupy = {'ocr': projekt / f'{dataset}_ocr', 'metadata': projekt / f'{dataset}_metadata'}
    obsah: dict = {}

    def hotove(krok: str, rels: list) -> list:
        vysledek = []
        for r in rels:
            zaznam = PurePosixPath(zaznam_md(r))
            adresar = vystupy[krok] / str(zaznam.parent)
            if adresar not in obsah:
                try:
                    obsah[adresar] = frozenset(os.listdir(adresar))
                except OSError:
                    obsah[adresar] = frozenset()
            if zaznam.name in obsah[adresar]:
                vysledek.append(r)
        return vysledek

    s = dict.fromkeys(('casti', 'casti_hotovo', 'casti_jen_ocr', 'casti_rozpracovano', 'casti_ceka', 'casti_chyba',
                       'casti_bez_stranek', 'pdf', 'stranky', 'ocr_pdf', 'ocr_stranky', 'metadata_pdf',
                       'metadata_stranky', 'vadne_pdf'), 0)
    neuplne = False
    for txt in sorted(casti.glob('cast-*.txt')) if casti.is_dir() else []:
        if time.monotonic() >= konec:
            neuplne = True
            break
        stem = txt.stem
        rels = [r for r in txt.read_text().splitlines() if r]
        stranky = nacti_stranky(txt.with_suffix('.stranky'))
        if not txt.with_suffix('.stranky').exists():
            s['casti_bez_stranek'] += 1
        ma = {z: (casti / f'{stem}.{z}').exists() for z in ('ocr-hotovo', 'metadata-hotovo', 'chyba')}
        s['casti'] += 1
        if ma['metadata-hotovo']:
            s['casti_hotovo'] += 1
        elif ma['chyba']:
            s['casti_chyba'] += 1
        elif (casti / f'{stem}.zabrano').exists():
            s['casti_rozpracovano'] += 1
        elif ma['ocr-hotovo']:
            s['casti_jen_ocr'] += 1
        else:
            s['casti_ceka'] += 1
        s['pdf'] += len(rels)
        s['stranky'] += sum(stranky.values())
        vadne_ocr = nacti_vadne(casti / f'{stem}.ocr-vadne')
        vadne_meta = vadne_ocr.keys() | nacti_vadne(casti / f'{stem}.metadata-vadne').keys()
        s['vadne_pdf'] += len(vadne_meta)
        ocr = [r for r in rels if r not in vadne_ocr] if ma['ocr-hotovo'] or ma['metadata-hotovo'] \
            else hotove('ocr', rels)
        meta = [r for r in rels if r not in vadne_meta] if ma['metadata-hotovo'] \
            else hotove('metadata', rels) if ma['ocr-hotovo'] else []
        for krok, h in (('ocr', ocr), ('metadata', meta)):
            s[f'{krok}_pdf'] += len(h)
            s[f'{krok}_stranky'] += sum(stranky.get(r, 0) for r in h)
    return {'dataset': dataset, 'cas': time.time(), 'trvani_s': round(time.monotonic() - t0, 1), 'neuplne': neuplne,
            **s}


def nacti_prehled(projekt: Path, dataset: str):
    """Poslední zapsaný přehled (P/zpracovani/D/prehled.json), None když chybí nebo je poškozený."""
    try:
        p = json.loads((projekt / 'zpracovani' / dataset / 'prehled.json').read_text())
    except (OSError, ValueError):
        return None
    return p if isinstance(p, dict) and isinstance(p.get('cas'), (int, float)) else None


def zapis_prehled(projekt: Path, dataset: str, limit_s: float = LIMIT_PREHLEDU_S):
    """Spočítá a zapíše přehled; None, když ho právě počítá jiný klient (zámek prehled.pocita, mkdir
    je atomický i na NFS; zámek starší než ZAMEK_PREHLEDU_S patří spadlému klientovi a převezme se)."""
    prac = projekt / 'zpracovani' / dataset
    zamek = prac / 'prehled.pocita'
    try:
        zamek.mkdir()
    except FileExistsError:
        try:
            if time.time() - zamek.stat().st_mtime < ZAMEK_PREHLEDU_S:
                return None
            zamek.rename(prac / f'prehled.pocita.stary-{int(time.time())}-{os.getpid()}')
            zamek.mkdir()
        except OSError:
            return None
        for stary in prac.glob('prehled.pocita.stary-*'):
            shutil.rmtree(stary, ignore_errors=True)
    try:
        p = prehled(projekt, dataset, limit_s)
        _zapis(prac / 'prehled.json', json.dumps(p, ensure_ascii=False, indent=1))
        return p
    finally:
        shutil.rmtree(zamek, ignore_errors=True)


def prehled_text(p: dict) -> str:
    def podil(a, b):
        return f'{a} z {b} ({a / b:.1%})' if b else f'{a} z {b}'
    return (f"{p['dataset']}: části {p['casti']} (hotovo {p['casti_hotovo']}, jen OCR {p['casti_jen_ocr']}, "
            f"rozpracováno {p['casti_rozpracovano']}, čeká {p['casti_ceka']}, chyba {p['casti_chyba']}, "
            f"bez počtu stránek {p['casti_bez_stranek']}); OCR dokumentů {podil(p['ocr_pdf'], p['pdf'])}, "
            f"stránek {podil(p['ocr_stranky'], p['stranky'])}; metadata dokumentů {podil(p['metadata_pdf'], p['pdf'])}; "
            f"vadných dokumentů {p.get('vadne_pdf', 0)}; výpočet {p['trvani_s']} s{' NEÚPLNÝ' if p['neuplne'] else ''}")


class Beh:
    """Jedna zabraná část ve vlastním vlákně: rozpočet souběhu a procesy právě běžícího kroku."""

    def __init__(self, txt: Path, zabor: Path, soubeh: int):
        self.txt, self.zabor, self.soubeh, self.stem = txt, zabor, soubeh, txt.stem
        self.krok = None
        self.procesy: list = []      # (Popen, Sledovani, kus, souběh procesu)
        self.vysledek = None
        self.vyjimka = None
        self.vlakno = None


def chyby_dokumentu(text: str) -> tuple:
    """(chyb dokumentů celkem, z toho přetížení proxy) z logu archivatoria."""
    radky = [r for r in text.splitlines() if CHYBA_DOKUMENTU in r]
    return len(radky), sum(je_pretizeni(r) for r in radky)


def vadne_dokumenty(text: str, rels: list, krok: str) -> dict:
    """rel → důvod: dokumenty s „Error processing <cesta>: <důvod>“ v logu archivatoria, mimo přetížení proxy
    (to není vada dokumentu). Cesta v logu je ve stromu kroku (…/cast-NNNN-KROK/i/<záznam>); u metadat je
    záznamem .md (zaznam_md)."""
    radky = [r.split(CHYBA_DOKUMENTU, 1)[1] for r in text.splitlines()
             if CHYBA_DOKUMENTU in r and not je_pretizeni(r)]
    vadne = {}
    for rel in rels:
        klic = (rel if krok == 'ocr' else zaznam_md(rel)) + ': '
        for r in radky:
            i = r.find(klic)
            if i >= 0 and (i == 0 or r[i - 1] == '/'):
                vadne[rel] = r[i + len(klic):].strip()[:500]
                break
    return vadne


def nacti_vadne(cesta: Path) -> dict:
    """cast-NNNN.KROK-vadne: rel → důvod (chybějící nebo poškozený soubor → prázdné)."""
    vysledek = {}
    try:
        for radek in cesta.read_text().splitlines():
            try:
                d = json.loads(radek)
                vysledek[d['rel']] = d.get('duvod', '')
            except (ValueError, KeyError, TypeError):
                continue
    except OSError:
        pass
    return vysledek


def soubeh_na_proces(celkem: int, procesu: int) -> int:
    """Celkový souběh klienta rozdělený mezi procesy (nahoru), nejvýš 64 na proces (limit archivatoria)."""
    return max(1, min(64, -(-celkem // procesu)))


def zaznam_md(rel: str) -> str:
    """Relativní cesta výstupního .md jako pdf_record_path v archivatoriu (složky pdf se přeskakují)."""
    p = PurePosixPath(rel)
    rodic = p.parent
    while rodic.name.lower() == 'pdf':
        rodic = rodic.parent
    return str(rodic / (p.stem + '.md'))


def staged_pdf(zaznam: str) -> str:
    """Kam archivatorium při OCR nalinkuje zdrojové PDF (staged_pdf_path)."""
    p = PurePosixPath(zaznam)
    return str(p.parent / 'pdf' / (p.stem + '.pdf'))


def kusy(rels: list, procesu: int) -> list:
    """Seznam rozdělený pro `procesu` procesů (souvislé kusy, prázdné vynechá)."""
    return [k for k in (rels[i * len(rels) // procesu:(i + 1) * len(rels) // procesu] for i in range(procesu)) if k]


def _zapis(cesta: Path, text: str) -> None:
    cesta.parent.mkdir(parents=True, exist_ok=True)
    # pid i vlákno: stav píše hlášení z vlákna i hlavní běh zároveň
    tmp = cesta.with_name(f'.{cesta.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    tmp.write_text(text)
    os.replace(tmp, cesta)


def vytvor_seznam(dataset: Path, seznam: Path) -> int:
    """Výpis jako `find D -type f -printf '%s\\t%P\\n' | LC_ALL=C sort -t$'\\t' -k2`."""
    radky = []
    for koren, adresare, soubory in os.walk(dataset):
        adresare.sort()
        for jmeno in soubory:
            cesta = os.path.join(koren, jmeno)
            if os.path.isfile(cesta) and not os.path.islink(cesta):
                radky.append((os.path.relpath(cesta, dataset), os.path.getsize(cesta)))
    radky.sort(key=lambda r: r[0].encode('utf-8', 'surrogateescape'))
    _zapis(seznam, ''.join(f'{v}\t{r}\n' for r, v in radky))
    return len(radky)


def rozdel(seznam: Path, casti: Path, max_bajtu: int = MAX_BAJTU, max_pdf: int = MAX_PDF) -> list:
    """Seřazená PDF ze seznamu po částech: uvnitř adresáře 1. úrovně, nejvýš max_bajtu a max_pdf."""
    if casti.is_dir() and any(casti.glob('cast-*.txt')):
        raise Chyba(f'části v {casti} už existují; nové rozdělení jen po jejich ručním odstranění')
    vysledek, aktualni, bajtu, klic = [], [], 0, None

    def uloz():
        cesta = casti / f'cast-{len(vysledek) + 1:04d}.txt'
        _zapis(cesta, ''.join(r + '\n' for r in aktualni))
        vysledek.append(cesta)

    for radek in seznam.read_text().splitlines():
        velikost, rel = radek.split('\t', 1)
        if not rel.lower().endswith('.pdf'):
            continue
        k = rel.split('/', 1)[0] if '/' in rel else ''
        if aktualni and (k != klic or bajtu + int(velikost) > max_bajtu or len(aktualni) >= max_pdf):
            uloz()
            aktualni, bajtu = [], 0
        aktualni.append(rel)
        bajtu += int(velikost)
        klic = k
    if aktualni:
        uloz()
    return vysledek


class Klient:
    def __init__(self, projekt: Path, dataset: str, prikaz: list, *, klic: Path, tokenizer: Path, temata: Path,
                 stitky: Path, konec: float, url: str = URL, uloha: str = '', uzel: str = '', scratch: Path,
                 soubeh: int = 32, procesu: int = 2, cerstvost_s: float = CERSTVOST_S,
                 rezerva_s: float = REZERVA_S, min_zbyva_s: float = MIN_ZBYVA_S, hlaseni_s: float = HLASENI_S,
                 cekani_na_ukonceni_s: float = CEKANI_NA_UKONCENI_S,
                 cekani_pri_pretizeni_s: float = CEKANI_PRI_PRETIZENI_S,
                 max_casti: int = MAX_CASTI, kontrola_s: float = KONTROLA_S,
                 cekani_na_cizi_s: float = CEKANI_NA_CIZI_S, hlaseni_url=None,
                 prehled_s: float = PREHLED_S, vadnych_podil: float = MAX_VADNYCH_PODIL):
        self.vstup, self.ocr, self.meta = projekt / dataset, projekt / f'{dataset}_ocr', projekt / f'{dataset}_metadata'
        prac = projekt / 'zpracovani' / dataset
        self.casti, self.logy, self.stav_soubor = prac / 'casti', prac / 'logy', prac / 'stav' / f'{uloha or "mistni"}.json'
        self.prikaz, self.klic, self.tokenizer, self.temata, self.stitky = prikaz, klic, tokenizer, temata, stitky
        self.konec, self.url, self.uloha, self.uzel, self.scratch = konec, url, uloha, uzel, Path(scratch)
        self.soubeh, self.procesu = soubeh, procesu
        self.cerstvost_s, self.rezerva_s, self.min_zbyva_s, self.hlaseni_s = cerstvost_s, rezerva_s, min_zbyva_s, hlaseni_s
        self.cekani_na_ukonceni_s, self.cekani_pri_pretizeni_s = cekani_na_ukonceni_s, cekani_pri_pretizeni_s
        self.pretizeni = 0
        self.dataset = dataset
        self.max_casti, self.kontrola_s, self.cekani_na_cizi_s = max_casti, kontrola_s, cekani_na_cizi_s
        self.vadnych_podil = vadnych_podil
        self._vadne: dict = {}       # (část, krok) → (popis chyb dokumentů, jen vadné?) posledního běhu kroku
        # None: z url (produkce), '': hlášení na proxy vypnuté (testy)
        self.hlaseni_url = hlaseni_url_z(url) if hlaseni_url is None else hlaseni_url
        self._klic_text = None
        self._hlaseni_chyba = None
        self.start = time.time()
        self.hotove: list = []
        self.neuspesne: list = []
        self.prace: dict = {}        # část → {cast, krok, rels, zabor, soubeh}, v pořadí zabrání
        self._zamek = threading.Lock()
        self._zmena = threading.Event()
        self._sledovane: list = []   # Sledovani všech procesů archivatoria v tomto běhu (stránky v hlášení)
        self.projekt, self.prehled_s = projekt, prehled_s
        self._prehled_vlakno = None
        self._prehled_poslany = (None, -math.inf)   # (cas přehledu, monotonic odeslání)

    def zbyva(self) -> float:
        return self.konec - time.time()

    # --- zabírání částí -----------------------------------------------------------------
    def _zivy(self, zabor: Path) -> bool:
        try:
            hl = zabor / 'hlaseni'
            cas = hl.stat().st_mtime if hl.exists() else zabor.stat().st_mtime
        except FileNotFoundError:
            return False
        return time.time() - cas < self.cerstvost_s

    def _zaber(self, stem: str):
        zabor = self.casti / f'{stem}.zabrano'
        for _ in range(2):
            try:
                zabor.mkdir()
            except FileExistsError:
                if self._zivy(zabor):
                    return None
                try:   # zabrání spadlé úlohy: přejmenovat (atomické), ať ho převezme jen jedna úloha
                    zabor.rename(self.casti / f'{stem}.zabrano.stare-{int(time.time())}-{self.uloha or os.getpid()}')
                except OSError:
                    return None
                continue
            _zapis(zabor / 'uloha.json', json.dumps({'uloha': self.uloha, 'uzel': self.uzel, 'od': time.time()}))
            (zabor / 'hlaseni').touch()
            return zabor
        return None

    def _dalsi(self):
        for txt in sorted(self.casti.glob('cast-*.txt')):
            stem = txt.stem
            if stem in self.neuspesne or (self.casti / f'{stem}.metadata-hotovo').exists() \
                    or self._konecna_chyba(stem):
                continue
            zabor = self._zaber(stem)
            if zabor is not None:
                return txt, zabor
        return None

    def _cizi_rozpracovane(self) -> bool:
        """Drží jiná úloha živé zabrání části, kterou by tento klient ještě mohl zpracovat?"""
        for txt in sorted(self.casti.glob('cast-*.txt')):
            stem = txt.stem
            if stem in self.neuspesne or (self.casti / f'{stem}.metadata-hotovo').exists() \
                    or self._konecna_chyba(stem):
                continue
            if self._zivy(self.casti / f'{stem}.zabrano'):
                return True
        return False

    def _konecna_chyba(self, stem: str) -> bool:
        """Část s .chyba se už nezkouší. Výjimka: .chyba starší verze (bez počtu vadných, před pravidlem
        MAX_VADNYCH_PODIL) dostane ještě jeden pokus, ať se na ni pravidlo použije."""
        try:
            text = (self.casti / f'{stem}.chyba').read_text()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        try:
            return 'vadnych' in json.loads(text)
        except (ValueError, TypeError):
            return True

    # --- hlášení ------------------------------------------------------------------------
    def _hotovo_vystupu(self, krok: str, rels: list) -> int:
        return len(self._hotove_rels(krok, rels))

    def _hotove_rels(self, krok: str, rels: list) -> list:
        out = self.ocr if krok == 'ocr' else self.meta
        return [r for r in rels if (out / zaznam_md(r)).exists()]

    def _polozka_hlaseni(self, p: dict) -> dict:
        hotove = self._hotove_rels(p['krok'], p['rels']) if p['krok'] else []
        mapa = p.get('stranky') or {}
        return {'cast': p['cast'], 'krok': p['krok'], 'pdf': len(p['rels']), 'hotovo': len(hotove),
                'soubeh': p['soubeh'],
                'stranky': sum(mapa.values()) if mapa else None,
                'stranky_hotovo': sum(mapa.get(r, 0) for r in hotove) if mapa else None}

    def _hlas(self, stav: str = 'bezi', duvod: str = '') -> None:
        with self._zamek:
            prace = [dict(p) for p in self.prace.values()]
            hotove, neuspesne = list(self.hotove), list(self.neuspesne)
        for p in prace:
            try:
                (p['zabor'] / 'hlaseni').touch()
            except OSError:
                pass
        polozky = [self._polozka_hlaseni(p) for p in prace]
        with self._zamek:
            sledovane = list(self._sledovane)
        stranky_ocr = sum(s.rozpoznano_stranek() for s in sledovane)
        prvni = polozky[0] if polozky else {'cast': None, 'krok': None, 'pdf': 0, 'hotovo': 0}
        zprava = {
            'uloha': self.uloha, 'uzel': self.uzel, 'dataset': self.dataset, 'stav': stav, 'duvod': duvod,
            'start': self.start, 'konec_walltime': self.konec, 'hlaseni': time.time(),
            'soubeh': self.soubeh * self.procesu, 'procesu': self.procesu, 'stranky_ocr': stranky_ocr,
            # první (nejstarší) část i nahoře: starší `archiv.py stav` a čtení přes MCP
            'cast': prvni['cast'], 'krok': prvni['krok'], 'pdf': prvni['pdf'], 'hotovo': prvni['hotovo'],
            'prace': polozky, 'hotove_casti': hotove, 'neuspesne_casti': neuspesne, 'pretizeni': self.pretizeni}
        _zapis(self.stav_soubor, json.dumps(zprava, ensure_ascii=False, indent=1))
        self._posli_hlaseni(zprava)

    def _posli_hlaseni(self, zprava: dict, url=None) -> None:
        """Hlášení na llm-proxy (POST …/v1/archiv/hlaseni, s url přehled); výpadek klienta nezastaví,
        jen řádek do stderr."""
        if not self.hlaseni_url:
            return
        try:
            if self._klic_text is None:
                self._klic_text = self.klic.read_text().strip()
            posli_json(url or self.hlaseni_url, self._klic_text, zprava)
            self._hlaseni_chyba = None
        except (OSError, ValueError) as e:
            ted = time.time()
            if self._hlaseni_chyba is None or ted - self._hlaseni_chyba > HLASENI_CHYBA_ZNOVU_S:
                print(f'archiv: hlášení na proxy selhalo: {e}', file=sys.stderr, flush=True)
                self._hlaseni_chyba = ted

    def _hlasic(self, stop: threading.Event) -> None:
        while not stop.wait(self.hlaseni_s):
            try:
                self._hlas()
                self._prehled()
            except OSError as e:
                print(f'archiv: hlášení selhalo: {e}', file=sys.stderr, flush=True)

    def _prehled(self) -> None:
        """Přehled datasetu pro proxy: starší než prehled_s přepočítá na pozadí (jen jeden klient naráz),
        nový pošle hned, stejný nejdřív po PREHLED_ZNOVU_S."""
        if not self.hlaseni_url:
            return
        p = nacti_prehled(self.projekt, self.dataset)
        if (p is None or time.time() - p['cas'] >= self.prehled_s) and \
                (self._prehled_vlakno is None or not self._prehled_vlakno.is_alive()):
            def pocitej():
                try:
                    novy = zapis_prehled(self.projekt, self.dataset)
                except OSError as e:
                    print(f'archiv: přehled datasetu selhal: {e}', file=sys.stderr, flush=True)
                    return
                if novy is not None:
                    self._posli_prehled(novy)
            self._prehled_vlakno = threading.Thread(target=pocitej, daemon=True)
            self._prehled_vlakno.start()
        if p is not None:
            self._posli_prehled(p)

    def _posli_prehled(self, p: dict) -> None:
        with self._zamek:
            cas, kdy = self._prehled_poslany
            if p['cas'] == cas and time.monotonic() - kdy < PREHLED_ZNOVU_S:
                return
            if cas is not None and p['cas'] < cas:
                return
            self._prehled_poslany = (p['cas'], time.monotonic())
        self._posli_hlaseni(p, prehled_url(self.hlaseni_url))

    # --- jeden krok jedné části ---------------------------------------------------------
    def strom(self, krok: str, stem: str, rels: list, procesu: int) -> list:
        """Stromy symlinků (stejné relativní cesty) pro `procesu` procesů; prázdné vynechá."""
        zaklad = self.scratch / f'{stem}-{krok}'
        shutil.rmtree(zaklad, ignore_errors=True)
        stromy = []
        for i, kus in enumerate(kusy(rels, procesu)):
            strom = zaklad / str(i)
            for rel in kus:
                if krok == 'ocr':
                    dvojice = [(self.vstup / rel, rel)]
                else:
                    z = zaznam_md(rel)
                    dvojice = [(self.ocr / z, z)]
                    if (self.ocr / staged_pdf(z)).exists():
                        dvojice.append((self.ocr / staged_pdf(z), staged_pdf(z)))
                for zdroj, cil in dvojice:
                    (strom / cil).parent.mkdir(parents=True, exist_ok=True)
                    os.symlink(zdroj, strom / cil)
            stromy.append(strom)
        return stromy

    def _argumenty(self, krok: str, strom: Path, soubeh=None) -> list:
        out = self.ocr if krok == 'ocr' else self.meta
        a = [*self.prikaz, '-v', krok, str(strom), str(out), '--llm-provider', 'e-infra', '--llm-base-url', self.url,
             '--llm-api-key-file', str(self.klic), '--model', MODEL,
             '--concurrency', str(soubeh or self.soubeh)]
        if krok == 'ocr':
            return a + ['--mode', 'qwen38']
        return a + ['--model-think', 'medium', '--hierarchy-file', str(self.temata), '--tags-file', str(self.stitky),
                    '--llm-tokenizer-file', str(self.tokenizer)]

    def krok(self, krok: str, stem: str, rels: list, soubeh=None, beh=None) -> str:
        """ok | chyba | cas | pretizeni; soubeh = rozpočet části (výchozí celý souběh klienta)."""
        lhuta = self.zbyva() - self.rezerva_s
        if lhuta <= 0:
            return 'cas'
        rozpocet = soubeh or self.soubeh * self.procesu
        procesu = max(1, min(self.procesu, len(rels), rozpocet))
        na_proces = max(1, min(self.soubeh, rozpocet // procesu))
        self.logy.mkdir(parents=True, exist_ok=True)
        znacka = time.strftime('%Y%m%d-%H%M%S')
        procesy, sledovane = [], []
        env = {**os.environ, 'ARCHIVATORIUM_LLM_TIMEOUT_S': str(LIMIT_DOTAZU_S)}
        for i, (strom, kus) in enumerate(zip(self.strom(krok, stem, rels, procesu), kusy(rels, procesu))):
            log = self.logy / f'{stem}-{krok}-{znacka}-{self.uloha or os.getpid()}-{i}.log'
            f = open(log, 'w')
            procesy.append((subprocess.Popen(self._argumenty(krok, strom, na_proces), stdout=f,
                                             stderr=subprocess.STDOUT, env=env, start_new_session=True), f, log))
            sledovane.append((procesy[-1][0], Sledovani(log), kus, na_proces))
        with self._zamek:
            self._sledovane.extend(s for _, s, _, _ in sledovane)
            if beh is not None:   # najednou: do té doby se počítá celý rozpočet části
                beh.krok, beh.procesy = krok, sledovane
        try:
            return self._dokonci_krok(krok, stem, rels, procesy, lhuta)
        finally:
            if beh is not None:
                with self._zamek:
                    beh.procesy = []

    def _dokonci_krok(self, krok: str, stem: str, rels: list, procesy: list, lhuta: float) -> str:
        konec = time.monotonic() + lhuta
        vyprselo = False
        for p, _, _ in procesy:
            try:
                p.wait(timeout=max(0.0, konec - time.monotonic()))
            except subprocess.TimeoutExpired:
                vyprselo = True
                break
        if vyprselo:
            for p, _, _ in procesy:
                if p.poll() is None:
                    os.killpg(p.pid, signal.SIGTERM)
            # archivatorium (patch) dokončí rozpracované stránky a zapíše částečná .md
            do = time.monotonic() + self.cekani_na_ukonceni_s
            for p, _, _ in procesy:
                try:
                    p.wait(timeout=max(0.0, do - time.monotonic()))
                except subprocess.TimeoutExpired:
                    os.killpg(p.pid, signal.SIGKILL)
                    p.wait()
        for _, f, _ in procesy:
            f.close()
        if vyprselo:
            return 'cas'
        kody = [p.returncode for p, _, _ in procesy]
        chyb = pretizeni = 0
        texty = []
        for _, _, log in procesy:
            texty.append(log.read_text(errors='replace'))
            c, pr = chyby_dokumentu(texty[-1])
            chyb, pretizeni = chyb + c, pretizeni + pr
        hotove = set(self._hotove_rels(krok, rels))
        chybi = len(rels) - len(hotove)
        # Jen vadné dokumenty: všechny procesy doběhly s 0 a každý chybějící výstup má v logu skutečnou chybu
        # (ne přetížení). Jinak můžou chybět i nezpracované nebo přetížením odmítnuté dobré dokumenty.
        vadne = vadne_dokumenty('\n'.join(texty), rels, krok)
        chybejici = [r for r in rels if r not in hotove]
        jen_vadne = bool(vadne) and all(k == 0 for k in kody) and all(r in vadne for r in chybejici)
        popis = {**vadne, **{r: 'chybí výstup' for r in chybejici if r not in vadne}}
        with self._zamek:
            self._vadne[(stem, krok)] = (popis, jen_vadne)
        print(f'archiv: {stem} {krok}: kódy {kody}, chyb dokumentů {chyb} (přetížení {pretizeni}), '
              f'chybí výstupů {chybi}', flush=True)
        if chyb and chyb == pretizeni:
            return 'pretizeni'
        return 'ok' if all(k == 0 for k in kody) and not chyb and not chybi else 'chyba'

    def _zpracuj(self, txt: Path, zabor: Path, beh=None) -> str:
        stem = txt.stem
        rels = [r for r in txt.read_text().splitlines() if r]
        soubeh = beh.soubeh if beh is not None else self.soubeh * self.procesu
        stranky = nacti_stranky(txt.with_suffix('.stranky'))
        vsechny = rels
        for krok in ('ocr', 'metadata'):
            # metadata jen dokumentů, jejichž OCR prošlo (vadné z OCR vynechat)
            rels = [r for r in vsechny if r not in nacti_vadne(self.casti / f'{stem}.ocr-vadne')] \
                if krok == 'metadata' else vsechny
            if (self.casti / f'{stem}.{krok}-hotovo').exists():
                continue
            if self.zbyva() < self.min_zbyva_s:
                return 'cas'
            with self._zamek:
                self.prace[stem] = {'cast': stem, 'krok': krok, 'rels': rels, 'zabor': zabor, 'soubeh': soubeh,
                                    'stranky': stranky}
            self._hlas()
            t0 = time.time()
            bez_pokroku = 0
            while True:
                pred = self._hotovo_vystupu(krok, rels)
                vysledek = self.krok(krok, stem, rels, soubeh, beh)
                if vysledek != 'pretizeni':
                    break
                bez_pokroku = 0 if self._hotovo_vystupu(krok, rels) > pred else bez_pokroku + 1
                if bez_pokroku >= MAX_PRETIZENI_BEZ_POKROKU:
                    vysledek = 'chyba'
                    break
                self.pretizeni += 1
                print(f'archiv: {stem} {krok}: přetížení proxy, znovu za {self.cekani_pri_pretizeni_s:.0f} s '
                      f'({self.pretizeni}×, bez pokroku {bez_pokroku}×)', flush=True)
                self._hlas()
                time.sleep(self.cekani_pri_pretizeni_s)
                if self.zbyva() < self.min_zbyva_s:
                    return 'cas'
            if vysledek == 'cas':
                return 'cas'
            if vysledek == 'chyba':
                with open(self.casti / f'{stem}.pokusy', 'a') as f:
                    f.write(f'{time.time():.0f} {self.uloha} {krok}\n')
                pokusu = len((self.casti / f'{stem}.pokusy').read_text().splitlines())
                with self._zamek:
                    vadne, jen_vadne = self._vadne.pop((stem, krok), ({}, False))
                if pokusu < MAX_POKUSU:
                    with self._zamek:
                        self.neuspesne.append(stem)
                    return 'chyba'
                if not jen_vadne or len(vadne) > len(rels) * self.vadnych_podil:
                    _zapis(self.casti / f'{stem}.chyba', json.dumps(
                        {'krok': krok, 'pokusu': pokusu, 'uloha': self.uloha, 'vadnych': len(vadne),
                         'vadne': dict(list(vadne.items())[:20])}, ensure_ascii=False))
                    with self._zamek:
                        self.neuspesne.append(stem)
                    return 'chyba'
                _zapis(self.casti / f'{stem}.{krok}-vadne', ''.join(
                    json.dumps({'rel': r, 'duvod': d}, ensure_ascii=False) + '\n' for r, d in vadne.items()))
                print(f'archiv: {stem} {krok}: po {pokusu} pokusech pokračuje bez {len(vadne)} vadných '
                      f'z {len(rels)} dokumentů ({stem}.{krok}-vadne)', flush=True)
            _zapis(self.casti / f'{stem}.{krok}-hotovo', json.dumps(
                {'uloha': self.uloha, 'uzel': self.uzel, 'trvani_s': round(time.time() - t0), 'pdf': len(rels),
                 'vadnych': len(nacti_vadne(self.casti / f'{stem}.{krok}-vadne'))}))
            try:   # stará .chyba (nový pokus podle _konecna_chyba)
                (self.casti / f'{stem}.chyba').unlink()
            except FileNotFoundError:
                pass
        with self._zamek:
            self.hotove.append(stem)
        return 'ok'

    # --- překryv částí ---------------------------------------------------------------------
    def _vyuziti(self, b: Beh) -> int:
        """Kolik souběhu část právě využívá: u běžícího procesu zbývající dokumenty (nejvýš jeho souběh,
        aspoň 1), mimo běh kroku (start, pauza po přetížení) celý rozpočet části."""
        with self._zamek:
            krok, procesy = b.krok, list(b.procesy)
        if not procesy:
            return b.soubeh
        vyuziti = 0
        for proces, sledovani, kus, soubeh in procesy:
            if proces.poll() is not None:
                continue
            hotovo = sledovani.dokonceno() if krok == 'ocr' else self._hotovo_vystupu(krok, kus)
            vyuziti += max(1, min(soubeh, len(kus) - hotovo))
        return vyuziti

    def _cast_ve_vlakne(self, b: Beh) -> None:
        try:
            b.vysledek = self._zpracuj(b.txt, b.zabor, b)
        except BaseException as e:   # hlavní vlákno ji po úklidu vyhodí
            b.vyjimka = e
        finally:
            with self._zamek:
                self.prace.pop(b.stem, None)
            self._zmena.set()

    def _spust(self, txt: Path, zabor: Path, soubeh: int) -> Beh:
        b = Beh(txt, zabor, soubeh)
        b.vlakno = threading.Thread(target=self._cast_ve_vlakne, args=(b,), name=f'archiv-{txt.stem}', daemon=True)
        b.vlakno.start()
        return b

    def _uklid(self, b: Beh) -> None:
        shutil.rmtree(b.zabor, ignore_errors=True)
        shutil.rmtree(self.scratch / f'{b.stem}-ocr', ignore_errors=True)
        shutil.rmtree(self.scratch / f'{b.stem}-metadata', ignore_errors=True)

    def bez(self) -> dict:
        stop = threading.Event()
        vlakno = threading.Thread(target=self._hlasic, args=(stop,), daemon=True)
        vlakno.start()
        rozpocet = self.soubeh * self.procesu
        duvod, zabirat, vyjimka, behy = 'vse_hotovo', True, None, []
        try:
            while True:
                self._zmena.clear()
                for b in [b for b in behy if not b.vlakno.is_alive()]:
                    behy.remove(b)
                    self._uklid(b)
                    if b.vyjimka is not None:
                        vyjimka, zabirat = vyjimka or b.vyjimka, False
                    elif b.vysledek == 'cas':
                        duvod, zabirat = 'cas', False
                if zabirat and self.zbyva() < self.min_zbyva_s:
                    duvod, zabirat = 'malo_casu', False
                if zabirat and len(behy) < self.max_casti:
                    soubeh = soubeh_dalsi_casti(rozpocet, [self._vyuziti(b) for b in behy], self.max_casti)
                    if soubeh:
                        dalsi = self._dalsi()
                        if dalsi is not None:
                            behy.append(self._spust(*dalsi, soubeh=soubeh))
                            continue
                if not behy:
                    if zabirat and self._cizi_rozpracovane():
                        self._zmena.wait(self.cekani_na_cizi_s)
                        continue
                    break
                self._zmena.wait(self.kontrola_s)
        finally:
            for b in behy:
                b.vlakno.join()
                self._uklid(b)
                if b.vyjimka is not None:
                    vyjimka = vyjimka or b.vyjimka
                elif b.vysledek == 'cas':
                    duvod = 'cas'
            stop.set()
            vlakno.join()
            self._hlas('skoncila', duvod)
        if vyjimka is not None:
            raise vyjimka
        return {'duvod': duvod, 'hotove': self.hotove, 'neuspesne': self.neuspesne, 'pretizeni': self.pretizeni}


def stav(projekt: Path, dataset: str, cerstvost_s: float = CERSTVOST_S) -> dict:
    prac = projekt / 'zpracovani' / dataset
    casti = prac / 'casti'
    s = {'casti': 0, 'hotovo': 0, 'jen_ocr': 0, 'zabrano': 0, 'chyba': 0, 'ceka': 0, 'pdf_hotovo': 0, 'pdf': 0,
         'chybne': [], 'ulohy': []}
    for txt in sorted(casti.glob('cast-*.txt')) if casti.is_dir() else []:
        stem, n = txt.stem, sum(1 for r in txt.read_text().splitlines() if r)
        s['casti'] += 1
        s['pdf'] += n
        if (casti / f'{stem}.metadata-hotovo').exists():
            s['hotovo'] += 1
            s['pdf_hotovo'] += n
        elif (casti / f'{stem}.chyba').exists():
            s['chyba'] += 1
            s['chybne'].append(stem)
        elif (casti / f'{stem}.zabrano').exists():
            s['zabrano'] += 1
        elif (casti / f'{stem}.ocr-hotovo').exists():
            s['jen_ocr'] += 1
        else:
            s['ceka'] += 1
    for j in sorted((prac / 'stav').glob('*.json')) if (prac / 'stav').is_dir() else []:
        try:
            u = json.loads(j.read_text())
        except (OSError, ValueError):
            continue
        u['cerstve'] = time.time() - u.get('hlaseni', 0) < cerstvost_s
        s['ulohy'].append(u)
    return s


def stav_text(s: dict) -> str:
    radky = [f"části: {s['casti']}, hotovo {s['hotovo']}, jen OCR {s['jen_ocr']}, rozpracováno {s['zabrano']}, "
             f"čeká {s['ceka']}, chyba {s['chyba']}; PDF hotovo {s['pdf_hotovo']} z {s['pdf']}"]
    if s['chybne']:
        radky.append('chybné části: ' + ', '.join(s['chybne']))
    for u in s['ulohy']:
        if u.get('stav') == 'bezi' and u.get('cerstve'):
            prace = u.get('prace') or [{k: u.get(k) for k in ('cast', 'krok', 'hotovo', 'pdf')}]
            casti = ', '.join(f"{p.get('cast')} {p.get('krok')} {p.get('hotovo')}/{p.get('pdf')}" for p in prace)
            radky.append(f"úloha {u['uloha']} na {u['uzel']}: {casti}, "
                         f"do konce walltime {int(u['konec_walltime'] - time.time()) // 60} min")
    return '\n'.join(radky)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='archiv.py', description=__doc__.split('\n')[0])
    sub = ap.add_subparsers(dest='prikaz', required=True)
    for jmeno in ('rozdel', 'klient', 'stav', 'stranky', 'prehled'):
        p = sub.add_parser(jmeno)
        p.add_argument('--projekt', type=Path, required=True)
        p.add_argument('--dataset', required=True)
        if jmeno == 'rozdel':
            p.add_argument('--max-gib', type=float, default=MAX_BAJTU / 1024 ** 3)
            p.add_argument('--max-pdf', type=int, default=MAX_PDF)
        if jmeno == 'klient':
            p.add_argument('--archiv-dir', type=Path, required=True)
            p.add_argument('--konec', type=float, required=True, help='konec walltime (epoch)')
            p.add_argument('--url', default=URL)
            p.add_argument('--soubeh', type=int, default=32, help='souběh na proces archivatoria')
            p.add_argument('--soubeh-celkem', type=int, help='celkový souběh klienta (dělí se mezi procesy)')
            p.add_argument('--procesu', type=int, default=2)
        if jmeno == 'stranky':
            p.add_argument('--casti', default='', help='např. 1-20,25 (výchozí všechny bez .stranky)')
            p.add_argument('--vlaken', type=int, default=8)
            p.add_argument('--pdfinfo', default='pdfinfo')
            p.add_argument('--prepsat', action='store_true')
        if jmeno == 'prehled':
            p.add_argument('--archiv-dir', type=Path, help='s klíčem llm_api_key: přehled pošle i na proxy')
            p.add_argument('--url', default=URL)
    a = ap.parse_args(argv)
    if '/' in a.dataset or a.dataset in ('', '.', '..'):
        ap.error('dataset je jméno adresáře v projektu')
    try:
        if a.prikaz == 'rozdel':
            seznam = a.projekt / 'zpracovani' / f'{a.dataset}.seznam.tsv'
            if not seznam.exists():
                print(f'archiv: výpis {seznam} chybí, vytvářím', flush=True)
                vytvor_seznam(a.projekt / a.dataset, seznam)
            casti = rozdel(seznam, a.projekt / 'zpracovani' / a.dataset / 'casti',
                           int(a.max_gib * 1024 ** 3), a.max_pdf)
            print(f'archiv: {len(casti)} částí v {a.projekt / "zpracovani" / a.dataset / "casti"}')
        elif a.prikaz == 'klient':
            kod, python = a.archiv_dir / 'kod', a.archiv_dir / 'venv' / 'bin' / 'python'
            klic, tokenizer = a.archiv_dir / 'llm_api_key', a.archiv_dir / 'qwen3.8-27b-tokenizer.json'
            for nutne in (kod / 'archivatorium.py', python, klic, tokenizer, a.projekt / a.dataset):
                if not nutne.exists():
                    raise Chyba(f'chybí {nutne} (přípravná úloha: archiv-odeslat.sh --priprava)')
            scratch = Path(os.environ.get('SCRATCHDIR') or tempfile.mkdtemp(prefix='archiv-'))
            k = Klient(a.projekt, a.dataset, [str(python), str(kod / 'archivatorium.py')],
                       klic=klic, tokenizer=tokenizer,
                       temata=kod / 'topics' / 'NATO_themes_v2.yaml', stitky=kod / 'topics' / 'USEFUL_TAGS.yaml',
                       konec=a.konec, url=a.url, uloha=os.environ.get('PBS_JOBID', ''), uzel=socket.getfqdn(),
                       scratch=scratch, procesu=a.procesu,
                       soubeh=soubeh_na_proces(a.soubeh_celkem, a.procesu) if a.soubeh_celkem else a.soubeh)
            print('archiv: ' + json.dumps(k.bez(), ensure_ascii=False), flush=True)
        elif a.prikaz == 'stranky':
            try:
                casti = vyber_casti(a.casti)
            except ValueError as e:
                raise Chyba(str(e)) from None
            souhrn = spocitej_stranky(a.projekt, a.dataset, pdfinfo=a.pdfinfo, vlaken=a.vlaken, casti=casti,
                                      prepsat=a.prepsat)
            print(f"archiv: stránky spočítané u {len(souhrn)} částí, celkem {sum(s['stranek'] for s in souhrn)} "
                  f"stránek, neznámých PDF {sum(s['neznamych'] for s in souhrn)}", flush=True)
        elif a.prikaz == 'prehled':
            p = zapis_prehled(a.projekt, a.dataset)
            if p is None:
                raise Chyba('přehled právě počítá jiný klient (zpracovani/DATASET/prehled.pocita)')
            print('archiv: ' + prehled_text(p), flush=True)
            if a.archiv_dir is not None:
                try:
                    posli_json(prehled_url(hlaseni_url(a.url)), (a.archiv_dir / 'llm_api_key').read_text().strip(), p)
                except (OSError, ValueError) as e:
                    raise Chyba(f'odeslání přehledu na proxy selhalo: {e}') from None
                print('archiv: přehled odeslán na proxy', flush=True)
        else:
            print(stav_text(stav(a.projekt, a.dataset)))
    except Chyba as e:
        print(f'archiv: {e}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
