# Pôster A0 — Demo Day

The A0 portrait poster (841 × 1189 mm) for the Poster + Demo Day, in pt-BR. It is a single
HTML page printed to PDF by headless Chromium.

The poster is about the predictive (ML) module only: whether an overdue invoice is paid
within 30 days (payment propensity) and whether an invoice not yet due goes past 60 days
unpaid (future default). It covers what that module solves and delivers. The chat, the
voice call and the rules engine are left out; the title and the research question stay
because they are the thesis's own.

The layout is editorial: a strict two-column grid with 30 mm margins and gutter, nine
numbered sections (grey `01`–`09`, red uppercase letter-spaced title on a thin grey rule),
light fills instead of outlined boxes, and red as the one strong accent. Reading order:
contexto and a compact ética e LGPD list (left column) → the two models and their shared
training protocol → model results (test table against the majority class, permutation
importance, why average precision) → from prediction to the contact queue (queue
screenshot, recovery chart) → the predictive module's architecture, from data to what the
API delivers → conclusões → one QR code → referências.

![preview](poster-preview.png)

| File | What it is |
|---|---|
| `index.html` | The poster. Diagrams are inline SVG (vector), one SVG unit = 1 mm. |
| `poster.css` | Layout and the template's colours and type sizes. |
| `poster.js` | Fills the QR caption and measures the page in `?check` mode. |
| `qr-targets.conf` | **The only place the QR target lives.** |
| `qr/` | Generated: the QR SVG plus `targets.js`. Committed so `index.html` opens without a build. |
| `assets/` | The Católica SC logo (see "Template" below) and the queue screenshot `tela-fila.png` (see "Screenshot"). |
| `export-pdf.sh` | The build. `make poster` runs it. |
| `poster.pdf`, `poster-preview.png` | The output, committed (see "Why the PDF is committed"). |

## Build

```sh
make poster          # = poster/export-pdf.sh
```

Needs `chromium` (or `google-chrome`), `qrencode` and poppler (`pdfinfo`, `pdftoppm`). Nothing
is downloaded: no web fonts, no CDN. The script, in order:

1. regenerates the QR SVG and `qr/targets.js` from `qr-targets.conf`;
2. opens `index.html?check` headless, and **fails** if any visible text is under 20 pt or if
   anything comes within 4 mm of the footer bar;
3. prints `poster.pdf` (one page, A0) and checks it has exactly one page;
4. renders `poster-preview.png` at 40 dpi.

To preview while editing, open `index.html` in a browser (the page is laid out at real size;
zoom out). Print preview in Chrome shows the exact A0 page.

### How the 20 pt minimum is verified

Two independent measurements, both run on the current build:

- **In the browser** (`poster.js`, `?check`): every visible text node's computed `font-size`,
  multiplied by the SVG's screen transform for diagram labels, converted px → pt (× 0.75).
  The smallest is printed by the build (currently 20.00 pt, the references and source line).
  Text *inside* the screenshot is part of an image and is not measured by the build. It
  was sized by hand instead: the queue capture's smallest text prints at about 20 pt (see
  "Screenshot").
- **In the PDF**: `pdftotext -bbox poster.pdf -` gives each word's box; Liberation Sans' box
  is 1.117 em tall, so the smallest box (22.34 pt) is a 20.0 pt font. The PDF page is
  2383.92 × 3370.08 pt = 841 × 1189 mm, so these are real printed sizes.

Body text is 22–27 pt, captions 21 pt, chart labels 21.5–23.8 pt, section headings
32 pt, key numbers 70–76 pt, the title 56 pt.

## Changing the QR target

The poster has one QR code, to the production landing page, where every demo page is linked
(the queue, the two model previews, the chat and the call). Edit `PROD_URL` in
`qr-targets.conf` and run `make poster`; the caption under the code follows automatically.

The code is 96 mm, beside the call to action *"Aponte a câmera e teste os modelos"*. It uses
error correction level Q (25 %), so a scuffed print still scans. The build was checked by
rendering the PDF at 100 dpi and decoding it with `zbarimg`: it decodes to
`https://tcc.gabrielfr.com/`.

## Template (official, mandatory)

From `demoday/TEMPLATE_POSTER_PORTFOLIO.pptx` in The Portfolio Playbook — the institution's
own template for this poster, so using its logo and look here is its intended use.

| Element | Template | Here |
|---|---|---|
| Logo | `ppt/media/image1.jpeg`, top left | Same image; `assets/logo-catolica-sc-template.jpg` is the untouched original |
| Title | Arial bold, `#C00000`, centred right of the logo | Same, 56 pt, no subtitle |
| Author | bold italic, black | Same |
| E-mail | bold italic, `#000099` | Same (institutional e-mail from `rfc.pdf`) |
| Course line | bold italic, `#C00000`, text "Graduando do curso de Bacharelado em Engenharia de Software da Católica de SC" | Same text |
| Header rule | red bar `#C00000` across the page under the header | Same, 7.4 mm |
| Footer | red bar `#C00000` across the page, ~1 mm from the bottom edge | Same |
| Section headings | Arial bold uppercase `#C00000`, centred | Arial bold uppercase `#C00000`, left-aligned and letter-spaced, numbered (editorial style) |
| Body | Arial, black on white | Liberation Sans (metric-compatible with Arial), black on white |

The template's page is 800 × 950 mm; header sizes were scaled by 841/800 to A0 width.
The original logo is 384 × 142 px (≈ 45 dpi at poster size), so `assets/logo-catolica-sc.png`
is an 8× upscale of it, cleaned for print and with a transparent background — same artwork,
single colour `#AD283E` sampled from the original:

```sh
magick image1.jpeg -colorspace gray -filter Lanczos -resize 800% -blur 0x6 -level 38%,62% mask.png
magick -size 3072x1136 xc:"#AD283E" \( mask.png -negate \) -alpha off \
  -compose CopyOpacity -composite -depth 8 logo-catolica-sc.png
```

The template was checked for anything better: its `ppt/media/` holds only that same
384 × 142 JPEG (plus the example poster's screenshots), and the template PDF embeds the same
raster, so there is no vector logo to extract. An official vector logo from the
institution's communication office would be better still.

## Screenshot

`assets/tela-fila.png` is `/app/fila` as it looks today, captured on 2026-12-03 with
headless Chromium (puppeteer-core driving the system `chromium`) at 900 px wide and device
scale factor 5. Synthetic data only. It replaces the 2026-11-14 capture, whose styling (serif
heading, tinted card, drop shadow) the site no longer has.

The page itself is unchanged; the capture injects a print stylesheet that hides what the crop
does not show (banner, masthead, lead text, model facts, toolbar, caption, the *Cliente* and
*Detalhes* columns, rows after the third) and sets the root font to 20 px with headers, ids and
tags at 17 px. At 900 px printed across the 375 mm column, 17 px is 7.08 mm, about 20 pt.

To recapture: `docker compose up -d`, `collection db upgrade`, `collection tenant seed`,
`COLLECTION_TENANT=desenvolvimento collection train` (this rewrites `docs/model-synthetic-*.md`
with numbers for the run date; restore them, the poster cites the #71 reports), then
`collection serve`, open `/app/fila` with the `aviso_lido` cookie set and screenshot
`main.page` with the stylesheet below.

```css
html, body { font-size: 20px; }
.banner, .masthead, .back, .lead, .facts, .toolbar, caption, .rule, .pagenav, #estado { display: none !important; }
main.page { padding: 20px; max-width: none; }
h1 { font-size: 34px; margin: 0 0 16px; }
th { font-size: 17px; white-space: normal; vertical-align: bottom; line-height: 1.3; }
.id, .tag { font-size: 17px; }
th:nth-child(3), td:nth-child(3), th:nth-child(8), td:nth-child(8) { display: none; }
tbody tr:nth-child(n+4) { display: none; }
tbody tr:nth-child(3) td { border-bottom: 0; }
.bar { width: 70px; height: 5px; }
```

The chat and voice-call screenshots and the whole-system AWS diagram were dropped when the
poster moved its focus to the models; they are in the git history.

Figure 4, the predictive module's architecture, follows the code: `collection train`
(`src/collection/cli.py`) builds features from the history up to the reference date
(`features/build.py`, leakage tests in `tests/test_features.py`) on pseudonymised data
(`crypto.py`), and `models/store.py` publishes each champion as a `.joblib` in object
storage (S3 in production) with a versioned `platform_model` row holding its metrics. The
API loads the latest version at start-up (`api/app.py`, `load_published`) and serves
`POST /score`, `GET /queue`, `POST /preview` (with per-row SHAP contributions) and
`GET /models/{task}`, rejecting unknown feature columns with a 422. Update it if that path
changes.

## Where every number comes from

Each number also has an HTML comment next to it in `index.html` naming its source.

| On the poster | Value | Source |
|---|---|---|
| Dívidas de empresas, fim de 2025 | R$ 213 bi | Serasa Experian, *Indicador de Inadimplência das Empresas*, dez/2025 (as in `pitch/index.html`) — **external, not in `docs/`** |
| Empresas inadimplentes | 8,9 mi | same |
| Divisão dos dados, candidatos | 70/15/15 cronológica, 6 candidatos (LR · RF · XGBoost, peso de classe ou SMOTE), TimeSeriesSplit k = 5, escolha por precisão média | README *Predictive module*; `docs/model-synthetic-*.md`; article §3.1 |
| Os dois modelos | vencidas, no vencimento, pagas em 30 dias; a vencer, na emissão, além de 60 dias | README *Predictive tasks* |
| Tabela 1, pagamento | XGBoost + peso de classe; PM 0,856 (majoritária 0,691); AUC 0,742; revocação 0,963; acurácia 0,710 (majoritária 0,691); limiar 0,21; 69 % positivos; 1.677 faturas | `docs/model-synthetic-propensity.md`, *Test result* and *Against the majority-class baseline* (regenerated in #71) |
| Tabela 1, inadimplência | XGBoost + peso de classe; PM 0,406 (majoritária 0,166); AUC 0,809; revocação 0,632; acurácia 0,782 (majoritária 0,834); limiar 0,63; 17 % positivos; 1.617 faturas | `docs/model-synthetic-default.md`, same sections |
| 2,4× o palpite | 0,4062 / 0,1664 | same |
| Só 17 %, acerta 83 % | positive rate 16,64 %, majority accuracy 0,8336 | `docs/model-synthetic-default.md` |
| Figura 1 | top 4 by permutation importance on the test split | `docs/interpretability-synthetic-*.md`, *Permutation importance* |
| Recuperado a mais com contato escasso | +4,8 pp | `docs/experiment-results.md`, *Paired differences*, 2/day, system − semi-automated, +4.8 [+3.9, +5.8] |
| Curvas da Figura 3 | sistema 57,6 / 59,2 / 61,0 / 62,1 %; semiautomático 52,8 / 54,5 / 59,7 / 62,1 %; manual 52,5 / 53,9 / 57,9 / 62,1 % (2/4/8/16 por dia) | `docs/experiment-results.md`, *Arms by daily capacity* |
| Simulação | 30 replicações, IC 95 % | `docs/experiment-results.md`, generated header |
| Lembretes preventivos | 0,0 a 0,1 pp | `docs/experiment-results.md`, Finding 2 (ablation) |

The model metrics come from the synthetic generator, and `docs/model-synthetic-*.md` warns
they verify the training protocol rather than describe real payment behaviour. The poster
shows them the way the article's Table 2 does: next to the majority-class baseline, with that
caveat in the table's caption and in *Limitações*. The article's table predates the #71
retraining (it still names Random Forest as the default champion, PM 0,414); the poster
uses the current reports.

## Why the PDF is committed

`poster.pdf` (about 1 MB, most of it the screenshot) and `poster-preview.png` are tracked, like `cronograma.pdf` and unlike
`article/main.pdf`:

- the poster PDF *is* the deliverable ("Poster digital (PDF) com QR Code"), and teachers and
  the Wiki should be able to open it from GitHub without a Chromium build;
- it is small and changes rarely, so history cost is negligible;
- the article PDF stays untracked because it needs a 15-minute TeX image and is rebuilt from
  source on demand; the poster builds in seconds, so drift is cheap to fix — rebuild with
  `make poster` and commit source and PDF together.

The final PDF is also attached to the release.
