# smart-mirror-pbs

Spuštění chytrého zrcadla (SAM 3 live s hloubkovým laserem) jako dávkové
úlohy v PBS [MetaCentra](https://docs.metacentrum.cz). Úloha pustí na GPU uzlu
přes Singularity stejný image jako v Kubernetes,
`ghcr.io/jsitera/smart-mirror`. Stránka se pak otevře v Chrome na notebooku
přes SSH tunel.

Druhé použití: pracovník s Qwen3.8 pro proxy na sulis163, viz
[Qwen3.8 pracovník](#qwen38-pracovník-pro-proxy-na-sulis163).

Tohle repo obsahuje jen spouštěcí část. Zdrojový kód serveru a image je
v soukromém repu, sem se kopíruje při každé změně tagu image.

## Jednou předem (na frontendu)

```bash
git clone https://github.com/jsitera/smart-mirror-pbs /storage/plzen1/home/$USER/smart-mirror-pbs
mkdir -p ~/smart-mirror && chmod 700 ~/smart-mirror
(umask 077; cat > ~/smart-mirror/hf_token)      # vložit token Hugging Face, Ctrl-D
```

Token potřebuje přístup ke gated modelu `facebook/sam3`.

Spouštěcí soubory jsou v `/storage/plzen1/home/$USER/smart-mirror-pbs`. Data jsou zvlášť v `~/smart-mirror`:
- SIF image;
- váhy modelů;
- token;
- logy.

`git pull` tak nic z toho nepřepíše.

## Převod image (poprvé a po změně tagu)

Image se převádí na SIF jen jednou a pak se bere ze storage. Převod udělej
předem jako úlohu bez GPU, ať GPU úloha nečeká na stahování několika GB.
Parametry `-l` na příkazové řádce přebijí `#PBS` ve skriptu:

```bash
git -C /storage/plzen1/home/$USER/smart-mirror-pbs pull
qsub -v PULL_ONLY=1 -l select=1:ncpus=2:mem=16gb:scratch_local=40gb -l walltime=1:00:00 \
  /storage/plzen1/home/$USER/smart-mirror-pbs/smart-mirror.sh
```

Hotovo je, až je v `~/smart-mirror` soubor `smart-mirror-sha-….sif` bez
`.tmp`. Převod potřebuje ve scratchi zhruba 25 GB: stažené vrstvy, rozbalený
archiv a dočasné soubory Singularity. Když SIF chybí, udělá převod i GPU úloha, jen to déle trvá.

## Spuštění

```bash
git -C /storage/plzen1/home/$USER/smart-mirror-pbs pull
qsub /storage/plzen1/home/$USER/smart-mirror-pbs/smart-mirror.sh
```

Pokud `$HOME` na výpočetním uzlu neukazuje na stejnou storage jako na
frontendu, zadej adresář s daty výslovně:

```bash
qsub -v SM_DIR=/storage/<lokalita>/home/$USER/smart-mirror /storage/plzen1/home/$USER/smart-mirror-pbs/smart-mirror.sh
```

Úloha chce jednu GPU od Ampere výš (`gpu_cap=compute_80`, aspoň 20 GB). Hodí se
tedy A40, L40S, A100 i H100. Dál 4 CPU, 32 GB RAM, 40 GB scratch a 3 hodiny.
Frontu `gpu` PBS vybere sám.

První spuštění trvá déle:
- image (několik GB) se převede na SIF do `~/smart-mirror`;
- stáhnou se váhy SAM 3 a Depth Anything 3.

Další spuštění obojí vezmou ze storage.

## Připojení

Až úloha běží (`qstat -u $USER` ukáže stav `R`), najdeš příkaz pro tunel a
URL v souboru:

```bash
cat ~/smart-mirror/connect-<jobid>.txt
```

Výpočetní uzly MetaCentra jsou přístupné přímo, tunel tedy vede rovnou na
uzel úlohy. Na notebooku (Linux, macOS i PowerShell ve Windows 10/11):

```bash
ssh -N -L 8770:localhost:<port> <login>@<uzel>
```

Příkaz nic nevypíše a jen drží spojení, okno nech otevřené. Když je lokální
port 8770 obsazený, použij jiný (`-L 18770:…`) a uprav i URL.

V Chrome otevři `http://localhost:8770/?token=…`, stiskni **Start** a povol
kameru. Adresa `localhost` je pro Chrome secure context, takže kamera funguje
i bez HTTPS. Laser zapneš zaškrtávátkem **laser**.

Načtení modelů trvá pár minut, průběh je v `~/smart-mirror/server-<jobid>.log`.
Výstup samotné úlohy (GPU, ovladač, převod image) je průběžně
v `~/smart-mirror/job-<jobid>.log`. Soubor `.o` přijde až po skončení.
Soubor s URL i log obsahují token a mají práva jen pro tebe.

## Ukončení

```bash
qdel <jobid>
```

Úloha drží GPU, dokud nevyprší walltime nebo ji neukončíš.

## Když něco nejde

- **Starý ovladač GPU:** torch v image je pro CUDA 12.8 a potřebuje ovladač
  570+. Verzi ovladače vypíše úloha na začátku do `job-<jobid>.log`. Se starším
  ovladačem server spadne při načtení modelu. L40S na fobos měla 4. 11. 2026
  ovladač 610.57, to stačí.
- **`qsub` odmítne `gpu_cap`:** syntaxe se liší mezi PBS Pro a OpenPBS.
  Správný tvar ukáže [qsub assembler](https://my.metacentrum.cz/qsub-assembler).
- **Port:** úloha si volný port vybere sama, protože uzel sdílí víc úloh.
- **Proč úloha nestahuje přes `singularity build docker://…`:** ghcr.io
  vydává vrstvy přes odkazy do CDN, které platí jen pár minut. Vrstva
  s torchem má 4 GiB a za tu dobu se nestihne stáhnout. Singularity pak
  spadne (`stream error … PROTOCOL_ERROR`, `unexpected EOF`) a neumí navázat.
  Úloha proto stahuje vrstvy vlastním skriptem (čistý `python3`): po přerušení
  si vyžádá nový odkaz, pokračuje od místa, kde skončila, a kontroluje
  sha256. Z vrstev složí `docker-archive` a z něj postaví SIF. Ve výstupu
  uvidíš řádky „přerušeno na … MiB“, to je v pořádku.

## Qwen3.8 pracovník pro proxy na sulis163

Druhé použití repa je pracovník s Qwen3.8-27B (vLLM, image
`ghcr.io/jsitera/smart-mirror-llm`) pro API `https://smart-mirror.iotlab.zcu.cz/v1`.
Úloha si model pustí na své GPU a sama se SSH tunelem připojí k proxy na
sulis163, která jí posílá dotazy. Úloha nic neposlouchá: vLLM běží jen na
unixovém socketu ve scratchi (adresář 0700) a tunel smí na sulis163 vytvořit
jen ten jeden socket. Klientům aplikace se nic nemění, proxy rozhoduje, kam
dotaz pošle, a 15 minut před koncem walltime přestane úloze posílat nové dotazy.

Skripty: `llm-odeslat.sh` (odesílá úlohy) a `llm-pracovnik.sh` (vlastní úloha).
Ručně `qsub` nevolej, `llm-odeslat.sh` předá úloze cestu k repu a délku walltime.

### Jednou předem (na frontendu)

Data jsou na storage plzen1, ať je úloha najde z kteréhokoli uzlu:

```bash
git clone https://github.com/jsitera/smart-mirror-pbs /storage/plzen1/home/$USER/smart-mirror-pbs   # pokud ještě není
D=/storage/plzen1/home/$USER/smart-mirror-llm
mkdir -p $D && chmod 700 $D
ssh-keygen -t ed25519 -N '' -C llm-pracovnik -f $D/tunel_klic
cat $D/tunel_klic.pub          # poslat správci sulis163, ten ho povolí pro tunel
(umask 077; cat > $D/pracovnik_klic)   # vložit klíč pracovníka od správce sulis163, Ctrl-D
```

- `tunel_klic`: soukromý klíč pro tunel, zůstává jen v `$D`.
- `pracovnik_klic`: klíč, kterým proxy volá vLLM v úloze.

Bez obou souborů úloha hned skončí s hláškou, co chybí.

### Převod image (poprvé a po změně tagu)

```bash
git -C /storage/plzen1/home/$USER/smart-mirror-pbs pull
/storage/plzen1/home/$USER/smart-mirror-pbs/llm-odeslat.sh --pull-only
```

Úloha bez GPU (1 h, 60 GB scratch) převede image na
`$D/smart-mirror-llm-sha-….sif`. Váhy modelu (~30 GB) stáhne první GPU úloha
do `$D/hf` a další je vezmou odtud.

### Spuštění

```bash
/storage/plzen1/home/$USER/smart-mirror-pbs/llm-odeslat.sh                     # velké karty (H100, H100 NVL, RTX PRO 6000)
/storage/plzen1/home/$USER/smart-mirror-pbs/llm-odeslat.sh --zcu --karty l40   # L40 a L40S, fronta zcu (přednost na nich)
/storage/plzen1/home/$USER/smart-mirror-pbs/llm-odeslat.sh --zcu --karty l40 --uzel alfrid6.meta.zcu.cz   # jen L40S (alfrid6–9; L40 jsou alfrid1–4)
/storage/plzen1/home/$USER/smart-mirror-pbs/llm-odeslat.sh --pocet 3           # tři úlohy, každá jedna karta
/storage/plzen1/home/$USER/smart-mirror-pbs/llm-odeslat.sh --walltime 8:00:00  # výchozí 4:00:00
/storage/plzen1/home/$USER/smart-mirror-pbs/llm-odeslat.sh --zcu --nanecisto   # jen vypíše qsub
```

Úloha chce jednu GPU, 4 CPU, 32 GB RAM, 20 GB scratch a 4 hodiny. Je to záměrně
málo, ať se úloha dřív spustí. Karty vybírá `--karty`:

- `velke` (výchozí): `gpu_mem=79gb`, tedy H100 80 GB, H100 NVL a RTX PRO 6000
  (PBS bere 79gb jako 80 896 MiB; 80gb by vyřadilo H100 80 GB s 81 559 MiB).
- `l40`: `gpu_mem=44gb:gpu_cap=sm_89`, tedy L40 a L40S. Karty „48 GB“ mají v PBS
  46 068 MiB, `gpu_mem=45gb` je proto vyřadí. `gpu_cap` je u uzlu jediná přesná
  hodnota, ne minimum. Proxy těmto kartám dává menší počet souběžných dotazů
  (málo KV cache). A40 a RTX A6000 (sm_86) zatím nezkoušeno.
- `h100nvl`: `gpu_mem=90gb:gpu_cap=sm_90`, jen H100 NVL (bee, 95 830 MiB). Pro
  srovnávací měření karet.

Hodnoty z `pbsnodes -a` (30. 11. 2026). Start trvá kolem 10 minut a posledních 15 minut už úloha
nedostává nové dotazy, takže kratší walltime než 2 h se nevyplatí. GPU úlohu
`llm-odeslat.sh` neodešle, dokud není hotový převod obrazu (`--pull-only`). Model má kontext 81920 tokenů
stejně jako karta na sulis163 a na 40GB kartu by se s ním nevešel. Jiný adresář dat:
`LLM_DIR=… llm-odeslat.sh`.

Co se děje a kde:
- `$D/job-<číslo>.log`: průběh úlohy (karta, konec walltime, tunel);
- `$D/vllm-<číslo>.log`: vLLM; start trvá několik minut, napoprvé déle
  (stahování vah);
- stav u proxy: https://smart-mirror.iotlab.zcu.cz/llm-stav/ (přihlášení ZČU).
  Úloha se tu ukáže jako `pbs__<číslo>__<uzel>__<karta>…`, nejdřív ve stavu
  `startuje`, pak `pripraveny`, a je u ní zbývající walltime.

Ukončení: `qdel <jobid>`. Proxy si odpojení všimne do půl minuty a přestane
úloze posílat dotazy. Rozpracované dotazy dopadnou chybou, proto je lepší
nechat úlohu doběhnout (15 min před koncem už nic nového nedostává).

Tunel ověřuje klíč serveru sulis163 podle `llm-tunel-known_hosts` v tomto
repu, otisk `SHA256:1peyFliM2CesGcHSyBR8cskP9oxzk6Z7XHXnAKQOBJ0`. Když se tunel
nespojí, je chyba v `job-<číslo>.log` a úloha to zkouší znovu každých 10 s.

## Proměna obrazu z kamery

Třetí použití repa je pracovník pro stránku
`https://smart-mirror.iotlab.zcu.cz/promena/` (přihlášení ZČU): obraz z kamery
jde přes sulis163 do úlohy s modelem na kartě L40 nebo L40S a proměněný obraz
se vrací zpět. Image `ghcr.io/jsitera/smart-mirror-promena`. Úloha nic
neposlouchá: server běží jen na unixovém socketu ve scratchi (adresář 0700)
a tunel na sulis163 vytvoří socket `video__<úloha>__<uzel>__<karta>__<model>__<konec>.sock`.
Snímky z kamery se nikam neukládají, log serveru obsahuje jen čísla.

Skripty: `promena-odeslat.sh` (odesílá úlohu) a `promena-pracovnik.sh` (vlastní
úloha). Klíč tunelu je stejný jako u Qwen pracovníka
(`/storage/plzen1/home/$USER/smart-mirror-llm/tunel_klic`), nic nového se
správci sulis163 neposílá.

### Jednou předem

```bash
git -C /storage/plzen1/home/$USER/smart-mirror-pbs pull
D=/storage/plzen1/home/$USER/smart-mirror-promena
mkdir -p $D && chmod 700 $D
/storage/plzen1/home/$USER/smart-mirror-pbs/promena-odeslat.sh --pull-only     # převod image na SIF, bez GPU (1 h)
```

### Spuštění

```bash
/storage/plzen1/home/$USER/smart-mirror-pbs/promena-odeslat.sh --model falesny --walltime 1:00:00   # bez modelu, jen ověření cesty
/storage/plzen1/home/$USER/smart-mirror-pbs/promena-odeslat.sh --model streamdiffusion --zcu
/storage/plzen1/home/$USER/smart-mirror-pbs/promena-odeslat.sh --model krea --zcu
/storage/plzen1/home/$USER/smart-mirror-pbs/promena-odeslat.sh --model streamdiffusion --zkouska   # nejdřív změří fps a zpoždění (v logu)
/storage/plzen1/home/$USER/smart-mirror-pbs/promena-odeslat.sh --model krea --nanecisto            # jen vypíše qsub
```

Po změně tagu image (`IMAGE_TAG` v `promena-pracovnik.sh`) je potřeba znovu
`promena-odeslat.sh --pull-only`. StreamDiffusionV2 si při prvním startu stáhne
do `$D/hf` asi 17 GB vah (Wan2.1 T2V 1.3B včetně textového kodéru T5).

Úloha chce jednu kartu L40 nebo L40S (`gpu_mem=44gb:gpu_cap=sm_89`), 4 CPU,
32 GB RAM, 40 GB scratch a výchozí walltime 2 h. Model `falesny` jen prohodí
barevné kanály a ověří celou cestu bez vah. Na stránce může být najednou jeden
návštěvník na úlohu; 15 minut před koncem walltime už úloha nová spojení
nepřijímá. Stránka ukazuje model, kartu, fps, zpoždění a zbývající čas.

Co se děje a kde:
- `$D/job-<číslo>.log`: průběh úlohy (karta, konec walltime, tunel);
- `$D/server-<číslo>.log`: server s modelem (načtení, počty, žádné snímky);
- `$D/hf`: váhy modelů, stáhne je první úloha s daným modelem.

Ukončení: `qdel <jobid>`; stránka pak ukáže „model teď neběží“. Když se tunel
přeruší, úloha ho obnovuje s rostoucí pauzou (5 s až 5 min).

## Řídicí server MCP (`mcp/`)

Server ve frontě `oven`, přes který agent na sulis143 uvidí stav PBS (fáze 1 jen
čtení: tvoje úlohy, uzly s GPU, fronty). Příprava, spuštění a schvalování změn
přes `schval.sh` jsou v [mcp/README.md](mcp/README.md).

Před prvním spuštěním zkušební úloha ověří předpoklady:

```bash
git -C /storage/plzen1/home/$USER/smart-mirror-pbs pull
qsub /storage/plzen1/home/$USER/smart-mirror-pbs/mcp/overeni-oven.sh                 # nebo s -v VM_HOST=<adresa VM v cloudu>
bash /storage/plzen1/home/$USER/smart-mirror-pbs/mcp/overeni-oven.sh --nanecisto     # jen vypíše, co by zkoušela
```

Nic nemění, jen čte a zkouší spojení. Výsledky (`OVERENI <bod> OK|CHYBA …`) jsou
za pár minut v `/storage/plzen1/home/$USER/mcp-metacentrum/overeni-<úloha>/log`,
obnova lístku Kerberos se dopíše asi po 24 h. Vzorky výstupů PBS pro testy jsou v
`vzorky-<úloha>.tar.gz` vedle (obsahují login, nezveřejňovat).

## Licence

[Apache 2.0](LICENSE)

## Archivatorium po částech

Dávkové OCR a metadata archivních skenů ([archivatorium](https://github.com/honzas83/archivatorium))
nad daty na `/storage/plzen4-ntis/projects/NATOArchives`. Klienti běží jako úlohy PBS u dat
a volají model přes https://smart-mirror.iotlab.zcu.cz/v1; karty dávají pracovníci výše
(`llm-odeslat.sh`). Dataset se dělí na části (nejvýš 2 GiB nebo 3 000 PDF), klienti si je
zabírají, každou udělají celou (OCR do `DATASET_ocr`, pak metadata do `DATASET_metadata`)
a berou další. Přerušená část se převezme a pokračuje od poslední hotové stránky.

Skripty: `archiv-odeslat.sh` (odesílá úlohy), `archiv-uloha.sh` (úloha), `archiv.py` (řízení
částí, jen standardní knihovna), `archivatorium-soubeh.patch` (místní úpravy: `--concurrency` až 64, limit dotazu z prostředí,
šetrné ukončení na SIGTERM s uložením hotových stránek).

### Jednou předem (na frontendu)

```bash
mkdir -p /storage/plzen1/home/$USER/archivatorium && chmod 700 /storage/plzen1/home/$USER/archivatorium
# klíč API pro /v1 (od správce sulis163) do souboru llm_api_key, práva 0600
/storage/plzen1/home/$USER/smart-mirror-pbs/archiv-odeslat.sh --priprava
```

Příprava (asi 15 min, bez GPU) stáhne kód archivatoria, Python 3.12 a závislosti přesně podle
`uv.lock`, tokenizer Qwen3.8 (ověřený sha256) a poppler (vlastní kopie, uzly ho nemusí mít). V jejím výstupu jsou řádky
`OVERENI …`; všechny mají být bez `CHYBA`/`CHYBI` a `OVERENI v1 200`. Opakovat ji jde kdykoli.

### Rozdělení a spuštění

```bash
cd /storage/plzen1/home/$USER/smart-mirror-pbs
./archiv-odeslat.sh --rozdel Oxford_2026-09                 # části v …/zpracovani/Oxford_2026-09/casti
./llm-odeslat.sh --pocet 4                                    # karty (velké), pracovníci pro proxy
./archiv-odeslat.sh --klient Oxford_2026-09 --pocet 1         # 1 klient (8 CPU) na ~4 karty H100
./archiv-odeslat.sh --klient Oxford_2026-09 --soubeh 28        # souběh podle karet: 2× L40S (strop 14 na kartu)
./archiv-odeslat.sh --klient Oxford_2026-09 --soubeh 28 --zcu  # ve frontě zcu (alfrid, fairshare ZČU zvlášť), výchozí walltime 72 h
./archiv-odeslat.sh --klient Oxford_2026-09 --pocet 5 --soubeh 56 --zcu   # ostrý provoz: součet ≈ horní mez kapacity
./archiv-odeslat.sh --klient Oxford_2026-09 --walltime 2:00:00 --nanecisto   # jen vypíše qsub
```

Klient s 8 CPU stačí asi na 4 karty H100 nebo 6 RTX PRO 6000 (vykreslování stránek je na CPU).
`--soubeh` (výchozí 64) je počet dotazů rozpracovaných jedním klientem. Součet `--soubeh` všech
klientů nastav zhruba na součet stropů karet při plné sestavě (L40/L40S 14, H100 a RTX PRO 6000 32),
například 5 klientů po 56. Když je karet méně, přebytek čeká ve frontě proxy v pořadí příchodu (až 840 s);
když by čekání nestihl, proxy vrátí hned 429. Přetížení (429/503) klient nepočítá jako neúspěšný pokus:
počká 5 min a krok zopakuje, započte ho až po 3 opakováních bez nového hotového `.md`.
Klientů i pracovníků jde přidat nebo ubrat kdykoli; klient 30 min před koncem walltime nebere
další krok a 15 min před koncem pošle archivatoriu SIGTERM: to dokončí rozpracované stránky,
zapíše je (částečné `.md` doplní další běh) a skončí; klient pak část uvolní.
Přípravu (`--priprava`) nepouštěj, když běží klienti: přepisuje `kod/`, ze kterého běží.

### Stav

```bash
python3 archiv.py stav --projekt /storage/plzen4-ntis/projects/NATOArchives --dataset Oxford_2026-09
```

V `…/zpracovani/DATASET/`: `casti/cast-NNNN.txt` (seznam PDF), značky `.ocr-hotovo`,
`.metadata-hotovo`, `.pokusy`, `.chyba` (po 3 neúspěšných pokusech), zabrání `.zabrano/`
(převezme se po 15 min bez hlášení), `stav/<úloha>.json` (každou minutu) a `logy/`.
Chybnou část pustíš znovu smazáním `cast-NNNN.chyba` a `cast-NNNN.pokusy`.
