#!/usr/bin/env python3
"""Řízení archivatoria po částech v úlohách PBS MetaCentra (jen standardní knihovna, Python ≥ 3.9).

    archiv.py rozdel --projekt P --dataset D [--max-gib 2] [--max-pdf 3000]
    archiv.py klient --projekt P --dataset D --archiv-dir A --konec EPOCH [--soubeh-celkem 64 | --soubeh 32] [--procesu 2]
    archiv.py stav   --projekt P --dataset D

Vstup P/D, výstupy P/D_ocr a P/D_metadata (zadání autora), pracovní adresář P/zpracovani/D:
casti/cast-NNNN.txt (relativní cesty PDF), značky cast-NNNN.{ocr-hotovo,metadata-hotovo,pokusy,chyba},
zabrání cast-NNNN.zabrano/ (mkdir je atomický i na NFS), stav/<úloha>.json, logy/.
Návrh: docs/superpowers/specs/2026-12-18-archivatorium-pbs-design.md (soukromé repo smart-mirror)."""
import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath

MAX_BAJTU = 2 * 1024 ** 3
MAX_PDF = 3000
CERSTVOST_S = 900        # zabrání bez hlášení déle než 15 min převezme jiná úloha
REZERVA_S = 900          # archivatorium dostane SIGTERM 15 min před koncem walltime
CEKANI_NA_UKONCENI_S = 720   # ... a 12 min na dokončení rozpracovaných stránek (částečné .md), pak SIGKILL
MIN_ZBYVA_S = 1800       # krok se nezačne, když zbývá méně než 30 min
HLASENI_S = 60
MAX_POKUSU = 3
MODEL = 'qwen3.8-27b'
URL = 'https://smart-mirror.iotlab.zcu.cz/v1/'
CHYBA_DOKUMENTU = 'Error processing '
# Limit dotazu archivatoria (patch, ARCHIVATORIUM_LLM_TIMEOUT_S; OpenAI klient: čekání na každý bajt).
# Metadata jdou bez streamu: limit pokrývá frontu proxy (PROXY_FRONTA_S 840 s) i celé generování.
LIMIT_DOTAZU_S = 1500
# Přetížení proxy (429/503) se nepočítá jako pokus o část: krok se po pauze opakuje, dokud přibývají
# hotová .md; po MAX_PRETIZENI_BEZ_POKROKU opakováních bez nového .md se započte jako běžný pokus.
CEKANI_PRI_PRETIZENI_S = 300
MAX_PRETIZENI_BEZ_POKROKU = 3
ZNAKY_PRETIZENI = ('(HTTP 429)', '(HTTP 503)')


class Chyba(Exception):
    pass


def chyby_dokumentu(text: str) -> tuple:
    """(chyb dokumentů celkem, z toho přetížení proxy) z logu archivatoria."""
    radky = [r for r in text.splitlines() if CHYBA_DOKUMENTU in r]
    return len(radky), sum(any(z in r for z in ZNAKY_PRETIZENI) for r in radky)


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
                 cekani_pri_pretizeni_s: float = CEKANI_PRI_PRETIZENI_S):
        self.vstup, self.ocr, self.meta = projekt / dataset, projekt / f'{dataset}_ocr', projekt / f'{dataset}_metadata'
        prac = projekt / 'zpracovani' / dataset
        self.casti, self.logy, self.stav_soubor = prac / 'casti', prac / 'logy', prac / 'stav' / f'{uloha or "mistni"}.json'
        self.prikaz, self.klic, self.tokenizer, self.temata, self.stitky = prikaz, klic, tokenizer, temata, stitky
        self.konec, self.url, self.uloha, self.uzel, self.scratch = konec, url, uloha, uzel, Path(scratch)
        self.soubeh, self.procesu = soubeh, procesu
        self.cerstvost_s, self.rezerva_s, self.min_zbyva_s, self.hlaseni_s = cerstvost_s, rezerva_s, min_zbyva_s, hlaseni_s
        self.cekani_na_ukonceni_s, self.cekani_pri_pretizeni_s = cekani_na_ukonceni_s, cekani_pri_pretizeni_s
        self.pretizeni = 0
        self.start = time.time()
        self.hotove: list = []
        self.neuspesne: list = []
        self.prace = {'cast': None, 'krok': None, 'rels': [], 'zabor': None}
        self._zamek = threading.Lock()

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
                    or (self.casti / f'{stem}.chyba').exists():
                continue
            zabor = self._zaber(stem)
            if zabor is not None:
                return txt, zabor
        return None

    # --- hlášení ------------------------------------------------------------------------
    def _hotovo_vystupu(self, krok: str, rels: list) -> int:
        out = self.ocr if krok == 'ocr' else self.meta
        return sum((out / zaznam_md(r)).exists() for r in rels)

    def _hlas(self, stav: str = 'bezi', duvod: str = '') -> None:
        with self._zamek:
            p = dict(self.prace)
        if p['zabor'] is not None:
            try:
                (p['zabor'] / 'hlaseni').touch()
            except OSError:
                pass
        _zapis(self.stav_soubor, json.dumps({
            'uloha': self.uloha, 'uzel': self.uzel, 'stav': stav, 'duvod': duvod, 'start': self.start,
            'konec_walltime': self.konec, 'hlaseni': time.time(), 'cast': p['cast'], 'krok': p['krok'],
            'pdf': len(p['rels']), 'hotovo': self._hotovo_vystupu(p['krok'], p['rels']) if p['krok'] else 0,
            'hotove_casti': self.hotove, 'neuspesne_casti': self.neuspesne, 'pretizeni': self.pretizeni},
            ensure_ascii=False, indent=1))

    def _hlasic(self, stop: threading.Event) -> None:
        while not stop.wait(self.hlaseni_s):
            try:
                self._hlas()
            except OSError as e:
                print(f'archiv: hlášení selhalo: {e}', file=sys.stderr, flush=True)

    # --- jeden krok jedné části ---------------------------------------------------------
    def strom(self, krok: str, stem: str, rels: list, procesu: int) -> list:
        """Stromy symlinků (stejné relativní cesty) pro `procesu` procesů; prázdné vynechá."""
        zaklad = self.scratch / f'{stem}-{krok}'
        shutil.rmtree(zaklad, ignore_errors=True)
        kusy = [rels[i * len(rels) // procesu:(i + 1) * len(rels) // procesu] for i in range(procesu)]
        stromy = []
        for i, kus in enumerate(k for k in kusy if k):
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

    def _argumenty(self, krok: str, strom: Path) -> list:
        out = self.ocr if krok == 'ocr' else self.meta
        a = [*self.prikaz, '-v', krok, str(strom), str(out), '--llm-provider', 'e-infra', '--llm-base-url', self.url,
             '--llm-api-key-file', str(self.klic), '--model', MODEL, '--concurrency', str(self.soubeh)]
        if krok == 'ocr':
            return a + ['--mode', 'qwen38']
        return a + ['--model-think', 'medium', '--hierarchy-file', str(self.temata), '--tags-file', str(self.stitky),
                    '--llm-tokenizer-file', str(self.tokenizer)]

    def krok(self, krok: str, stem: str, rels: list) -> str:
        """ok | chyba | cas | pretizeni"""
        lhuta = self.zbyva() - self.rezerva_s
        if lhuta <= 0:
            return 'cas'
        self.logy.mkdir(parents=True, exist_ok=True)
        znacka = time.strftime('%Y%m%d-%H%M%S')
        procesy = []
        env = {**os.environ, 'ARCHIVATORIUM_LLM_TIMEOUT_S': str(LIMIT_DOTAZU_S)}
        for i, strom in enumerate(self.strom(krok, stem, rels, self.procesu)):
            log = self.logy / f'{stem}-{krok}-{znacka}-{self.uloha or os.getpid()}-{i}.log'
            f = open(log, 'w')
            procesy.append((subprocess.Popen(self._argumenty(krok, strom), stdout=f, stderr=subprocess.STDOUT, env=env,
                                             start_new_session=True), f, log))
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
        for _, _, log in procesy:
            c, pr = chyby_dokumentu(log.read_text(errors='replace'))
            chyb, pretizeni = chyb + c, pretizeni + pr
        chybi = len(rels) - self._hotovo_vystupu(krok, rels)
        print(f'archiv: {stem} {krok}: kódy {kody}, chyb dokumentů {chyb} (přetížení {pretizeni}), '
              f'chybí výstupů {chybi}', flush=True)
        if chyb and chyb == pretizeni:
            return 'pretizeni'
        return 'ok' if all(k == 0 for k in kody) and not chyb and not chybi else 'chyba'

    def _zpracuj(self, txt: Path, zabor: Path) -> str:
        stem = txt.stem
        rels = [r for r in txt.read_text().splitlines() if r]
        for krok in ('ocr', 'metadata'):
            if (self.casti / f'{stem}.{krok}-hotovo').exists():
                continue
            if self.zbyva() < self.min_zbyva_s:
                return 'cas'
            with self._zamek:
                self.prace = {'cast': stem, 'krok': krok, 'rels': rels, 'zabor': zabor}
            self._hlas()
            t0 = time.time()
            bez_pokroku = 0
            while True:
                pred = self._hotovo_vystupu(krok, rels)
                vysledek = self.krok(krok, stem, rels)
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
                if pokusu >= MAX_POKUSU:
                    _zapis(self.casti / f'{stem}.chyba', json.dumps({'krok': krok, 'pokusu': pokusu, 'uloha': self.uloha}))
                self.neuspesne.append(stem)
                return 'chyba'
            _zapis(self.casti / f'{stem}.{krok}-hotovo', json.dumps(
                {'uloha': self.uloha, 'uzel': self.uzel, 'trvani_s': round(time.time() - t0), 'pdf': len(rels)}))
        self.hotove.append(stem)
        return 'ok'

    def bez(self) -> dict:
        stop = threading.Event()
        vlakno = threading.Thread(target=self._hlasic, args=(stop,), daemon=True)
        vlakno.start()
        duvod = 'vse_hotovo'
        try:
            while True:
                if self.zbyva() < self.min_zbyva_s:
                    duvod = 'malo_casu'
                    break
                dalsi = self._dalsi()
                if dalsi is None:
                    break
                txt, zabor = dalsi
                try:
                    vysledek = self._zpracuj(txt, zabor)
                finally:
                    with self._zamek:
                        self.prace = {'cast': None, 'krok': None, 'rels': [], 'zabor': None}
                    shutil.rmtree(zabor, ignore_errors=True)
                    shutil.rmtree(self.scratch / f'{txt.stem}-ocr', ignore_errors=True)
                    shutil.rmtree(self.scratch / f'{txt.stem}-metadata', ignore_errors=True)
                if vysledek == 'cas':
                    duvod = 'cas'
                    break
        finally:
            stop.set()
            vlakno.join()
            self._hlas('skoncila', duvod)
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
            radky.append(f"úloha {u['uloha']} na {u['uzel']}: {u.get('cast')} {u.get('krok')} "
                         f"{u.get('hotovo')}/{u.get('pdf')}, do konce walltime {int(u['konec_walltime'] - time.time()) // 60} min")
    return '\n'.join(radky)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='archiv.py', description=__doc__.split('\n')[0])
    sub = ap.add_subparsers(dest='prikaz', required=True)
    for jmeno in ('rozdel', 'klient', 'stav'):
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
        else:
            print(stav_text(stav(a.projekt, a.dataset)))
    except Chyba as e:
        print(f'archiv: {e}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
