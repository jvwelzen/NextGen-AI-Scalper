# NextGen Scalper

NextGen Scalper is een lokale MetaTrader 5 trading bot met een Flask dashboard.
Deze versie is opgeschoond naar een vaste AI Chart / AI Basket aanpak: de bot
gebruikt nog maar een strategie, opent een basket met TP1, TP2 en TP3, zet de
resterende runners na TP1 naar break-even en beheert daarna trailing stops.

De bot draait lokaal op Windows, leest instellingen uit `.env`, en laat vrijwel
alles via het dashboard aanpassen zonder handmatig in bestanden te werken.

> Trading blijft risicovol. Test eerst op demo, gebruik kleine lotgroottes en
> wijzig instellingen stap voor stap.

## Screenshots

### Market Scanner

![NextGen market scanner](docs/images/dashboard-market.png)

### Statistics

![NextGen statistics panel](docs/images/statistics.png)

### Symbol Manager

![NextGen symbol manager](docs/images/symbol-manager.png)

### Settings

![NextGen settings panel](docs/images/settings-trading.png)

## Belangrijkste Onderdelen

- **AI Chart strategy**: vaste strategie voor alle actieve symbolen.
- **Symbol Manager**: per symbool risk, spread, ATR, entry distance, trailing,
  break-even en AI guardrails.
- **Settings**: MT5 connection, trading times, portfolio risk, execution,
  open profit lock en Open P&L Basket Guard.
- **Dashboard**: market scanner, open positions, trade history, statistics,
  console log en activity log.
- **Trading-day reset**: lokale reset via `LOCAL_TIMEZONE` en
  `TRADING_DAY_RESET_TIME`.
- **Open Profit Lock**: kan winst op open positieve trades veiligstellen in een
  normale en snelle cyclus.
- **Open P&L Basket Guard**: kan alle open bot-posities sluiten zodra de totale
  floating P&L boven je ingestelde dollarwaarde komt.
- **Exact broker symbols**: symbolen zoals `CL-OIL` blijven met streepje
  bewaard in `.env`.

## Installatie

### 1. Vereisten

- Windows
- MetaTrader 5 geinstalleerd
- Een MT5 demo- of live-account
- Python 3.10 of nieuwer
- Algo Trading ingeschakeld in MT5

Installeer eerst MT5 en log minimaal een keer handmatig in op het account dat je
wil gebruiken. Controleer ook of de symbolen zichtbaar zijn in Market Watch.

### 2. Projectmap Klaarzetten

Pak de zip uit naar een vaste map, bijvoorbeeld:

```powershell
C:\Users\<jouw naam>\Documents\NextGen
```

Open daarna PowerShell in die map.

### 3. Python Dependencies Installeren

```powershell
pip install -r requirements.txt
```

Dependencies:

- `MetaTrader5`
- `pandas`
- `numpy`
- `flask`
- `waitress`
- `python-dotenv`

### 4. .env Aanmaken

Kopieer `.env.example` naar `.env`:

```powershell
Copy-Item .env.example .env
```

Vul daarna minimaal deze velden in:

```env
MT5_LOGIN=12345678
MT5_PASSWORD=jouw_wachtwoord
MT5_SERVER=Broker-Demo
MT5_PATH=C:/Program Files/MetaTrader 5/terminal64.exe
```

Je kunt dit ook via het dashboard doen bij de eerste start. Als `.env` ontbreekt
of leeg is, opent de bot in setup mode en vraagt hij om je MT5 gegevens.

### 5. Bot Starten

```powershell
python main.py
```

Open daarna:

```text
http://localhost:5001
```

Als je `DASHBOARD_PORT` aanpast, gebruik je die poort in de URL.

## Dashboard Routes

| Route | Doel |
|---|---|
| `/` | Automatisch dashboard. Phones krijgen de mobiele versie. |
| `/classic` | Classic NextGen dashboard. |
| `/mobile` | Compact mobiel dashboard. |

Tablets gebruiken normaal het desktopdashboard.

## Eerste Controle Na Start

Controleer na het starten:

1. Bovenin staat `MT5 / CONNECTED`.
2. Balance en equity worden gevuld.
3. Market Scanner toont de symbolen uit `SYMBOLS`.
4. Activity Log toont geen MT5 login error.
5. Symbol Manager bevat per symbool waarden voor risk, spread en AI guardrails.

Als MT5 niet verbindt, controleer:

- `MT5_LOGIN`
- `MT5_PASSWORD`
- `MT5_SERVER`
- `MT5_PATH`
- of MT5 al ingelogd is
- of Algo Trading aan staat

## Hoe De Bot Werkt

Per loop doet de bot grofweg dit:

1. Leest actieve symbolen uit `SYMBOLS`.
2. Haalt M1, M15 en H1 candles uit MT5.
3. Berekent regime, score, ATR, RSI en richting.
4. Controleert trading sessions, spread, cooldowns en portfolio risk.
5. Laat AI Chart een tradeplan bouwen.
6. Plaatst een basket met TP1, TP2 en TP3.
7. Beheert open posities met break-even, trailing en open profit lock.
8. Schrijft logs, trade snapshots en statistics data weg.

AI Chart is de vaste strategie. Er is geen strategie-aan/uit knop meer.

## AI Chart / AI Basket

AI Chart bouwt een beschermd tradeplan met:

- richting: buy of sell
- stop-loss afstand
- TP1, TP2 en TP3
- confidence filter
- ATR-gebaseerde guardrails

De bot opent meerdere delen van dezelfde trade zodat TP1, TP2 en TP3 apart
kunnen sluiten. Na TP1 kan de rest naar break-even worden gezet. Daarna kan de
runner trailing stop updates krijgen.

## Settings

Settings zijn verdeeld in twee kolommen.

Links:

- Trading
- AI Strategy & Market Filters

Rechts:

- MT5 Connection
- Trading Sessions
- Portfolio Risk
- Open Profit Lock

Wijzigingen worden opgeslagen in `.env` en direct in de runtime-config geladen.
Voor de dashboardpoort geldt: de nieuwe poort wordt gebruikt bij de volgende
start.

### Trading

| Key | Betekenis |
|---|---|
| `MAGIC` | Uniek nummer waarmee de bot zijn eigen orders herkent. |
| `LOOP_DELAY` | Seconden tussen trading-loop scans. |
| `LOCAL_TIMEZONE` | Tijdzone voor dashboard, reset en lokale trade-indeling. |
| `TRADING_DAY_RESET_TIME` | Tijd waarop een nieuwe botdag begint. |
| `SESSION_TIME_MODE` | `local` of `utc` voor session start/end tijden. |
| `DASHBOARD_PORT` | Lokale webserverpoort. |

Gebruik per bot/account een uniek `MAGIC` nummer. Posities met een oud magic
nummer worden niet automatisch onderdeel van een nieuw magic nummer.

### Trading Sessions

Nieuwe entries mogen alleen tijdens actieve sessies. Open posities blijven ook
buiten sessies beheerd worden door trailing, break-even en profit lock.

| Key | Betekenis |
|---|---|
| `SESSION_LONDON_ENABLED` | London sessie aan/uit. |
| `SESSION_LONDON_START` / `SESSION_LONDON_END` | Start/einde uur. |
| `SESSION_NEWYORK_ENABLED` | New York sessie aan/uit. |
| `SESSION_NEWYORK_START` / `SESSION_NEWYORK_END` | Start/einde uur. |
| `SESSION_ASIA_ENABLED` | Asia/Tokyo sessie aan/uit. |
| `SESSION_ASIA_START` / `SESSION_ASIA_END` | Start/einde uur. |

Met `LOCAL_TIMEZONE=Europe/Amsterdam` en `SESSION_TIME_MODE=local` lees je deze
tijden zoals je ze op je klok ziet.

### AI Strategy & Market Filters

| Key | Betekenis |
|---|---|
| `AI_CHART_MIN_CONFIDENCE` | Minimum confidence voordat AI Chart een entry mag geven. |
| `AI_CHART_SCAN_COOLDOWN_SECS` | Tijd voordat hetzelfde symbool opnieuw wordt geanalyseerd. |
| `AI_CHART_MOMENTUM_LOOKBACK` | Bars voor momentumcontrole. |
| `AI_CHART_MIN_MOMENTUM_ATR` | Minimale beweging in ATR-eenheden. |
| `AI_CHART_TP1_ATR` | Fallback TP1 afstand in ATR. |
| `AI_CHART_TP2_ATR` | Fallback TP2 afstand in ATR. |
| `AI_CHART_TP3_ATR` | Fallback TP3 afstand in ATR. |
| `REGIME_*` | Regime en dashboard-score instellingen. |
| `ENTRY_COOLDOWN_SECS` | Cooldown tussen entries op hetzelfde symbool. |
| `TRAIL_COOLDOWN_SECS` | Cooldown tussen SL updates per ticket. |
| `MIN_STOP_FACTOR` | Extra marge boven broker stop/spread minimum. |
| `ORDER_DEVIATION_POINTS` | Slippage tolerance voor nieuwe orders. |
| `MANUAL_CLOSE_DEVIATION_POINTS` | Slippage tolerance voor dashboard close. |
| `PROTECTIVE_CLOSE_DEVIATION_POINTS` | Slippage tolerance voor profit-lock closes. |

### Portfolio Risk

Portfolio Risk blokkeert nieuwe entries als grenzen geraakt worden. Het sluit
niet zomaar verliezende trades.

| Key | Betekenis |
|---|---|
| `PORTFOLIO_RISK_ENABLED` | Master switch voor portfolio risk checks. |
| `PORTFOLIO_MAX_DRAWDOWN_PCT` | Max equity drawdown t.o.v. balance. |
| `PORTFOLIO_MAX_OPEN_RISK_PCT` | Max open risk over posities. |
| `PORTFOLIO_MAX_DAILY_LOSS_PCT` | Max dagverlies voordat entries stoppen. |
| `PORTFOLIO_MAX_DAILY_PROFIT_PCT` | Dagwinst waarbij entries stoppen. |
| `PORTFOLIO_MAX_DAILY_TRADES` | Max aantal AI-basket signalen per botdag. Een signaal kan TP1, TP2 en TP3 posities openen. |

### Open Profit Lock

Open Profit Lock kijkt naar positieve open trades en kan een deel sluiten om
winst veilig te stellen. Het is niet bedoeld om verliezers te compenseren.

Er zijn twee cycli:

- normaal: standaard iedere 300 seconden
- fast: standaard iedere 60 seconden

| Key | Betekenis |
|---|---|
| `OPEN_PROFIT_LOCK_ENABLED` | Normale profit-lock cyclus. |
| `OPEN_PROFIT_LOCK_INTERVAL_SECS` | Interval normale cyclus. |
| `OPEN_PROFIT_LOCK_MIN_PROFIT` | Minimale floating profit. |
| `OPEN_PROFIT_LOCK_FRACTION` | Deel van positie dat gesloten wordt. |
| `OPEN_PROFIT_LOCK_MIN_NET_GAIN` | Minimale winst op het te sluiten deel. |
| `OPEN_PROFIT_LOCK_FAST_ENABLED` | Snelle profit-lock cyclus. |
| `OPEN_PROFIT_LOCK_FAST_INTERVAL_SECS` | Interval snelle cyclus. |
| `OPEN_PROFIT_LOCK_FAST_MIN_PROFIT` | Minimale floating profit voor fast lock. |
| `OPEN_PROFIT_LOCK_FAST_FRACTION` | Deel dat fast lock sluit. |
| `OPEN_PROFIT_LOCK_FAST_MIN_NET_GAIN` | Minimale winst op het te sluiten deel. |

### Open P&L Basket Guard

Deze guard kijkt naar de totale floating P&L van alle open bot-posities.
Zodra die boven de ingestelde dollarwaarde komt, sluit hij de volledige
basket en zet hij daarna een entry cooldown. Daarna mag de bot opnieuw
beginnen met nieuwe signalen.

| Key | Betekenis |
|---|---|
| `OPEN_PNL_BASKET_GUARD_ENABLED` | Master switch voor volledige basket-close op open winst. |
| `OPEN_PNL_BASKET_GUARD_TARGET` | Totale floating P&L in dollars waarbij alles gesloten wordt. |
| `OPEN_PNL_BASKET_GUARD_COOLDOWN_SECS` | Cooldown na het leegmaken van de basket. |

## Symbol Manager

Symbol Manager is de bron voor instrument-specifieke instellingen. De namen
worden exact bewaard, inclusief symbolen met streepjes zoals `CL-OIL`.

### Risk & Entry

| Field | Betekenis |
|---|---|
| `RISK` | Percentage equity dat per entry geriskeerd wordt. |
| `SPREAD` | Maximale spread in broker-points voordat een entry wordt overgeslagen. |
| `MIN_SCORE` | Minimale dashboard market score voordat AI Chart een entry mag plaatsen. |
| `MIN_LIQUIDITY` | Minimale spreadkwaliteit van 0 tot 1; hoger betekent strakkere liquiditeit t.o.v. de spreadlimiet. |
| `ATR_MULT` | ATR-multiplier voor stopafstand. |
| `MIN_ENTRY_DIST` | Minimale afstand tot bestaande entry in ATR. |

### Stop & Target

| Field | Betekenis |
|---|---|
| `TRAIL_TRIGGER` | Winst in ATR voordat trailing mag starten. |
| `TRAIL_STEP` | Minimale ATR verbetering voordat SL opnieuw verplaatst wordt. |
| `BE_AFTER_TP1` | `1` zet runners na TP1 naar break-even, `0` doet dat niet. |
| `BE_OFFSET_ATR` | Extra ATR-offset voorbij entry bij break-even. |

### AI Basket Guardrails

| Field | Betekenis |
|---|---|
| `AI_MAX_ENTRY_DIST_ATR` | Maximale entry-afstand t.o.v. plan in ATR. |
| `AI_MAX_SL_ATR` | Maximale SL afstand in ATR. |
| `AI_MIN_TP1_ATR` | Minimale TP1 afstand in ATR. |
| `AI_MAX_TP1_ATR` | Maximale TP1 afstand in ATR. |
| `AI_MAX_TP2_ATR` | Maximale TP2 afstand in ATR. |
| `AI_MAX_TP3_ATR` | Maximale TP3 afstand in ATR. |

Alle actieve symbolen gebruiken AI Chart. Er is geen per-symbol AI checkbox meer.

## Trades En Statistics

### Trades

Het Trades paneel toont:

- open positions
- trade history
- close-knop per open positie
- filter op periode, dag en symbool

De bot gebruikt MT5 history plus het ingestelde `MAGIC` nummer om zijn eigen
trades te herkennen.

### Statistics

Statistics toont gesloten-trade prestaties per:

- symbol
- session
- entry hour
- weekday
- direction
- exit reason

Ook zichtbaar:

- net P&L
- win rate
- profit factor
- expectancy
- max drawdown
- profit capture
- MFE/MAE/giveback per groep

## Console En Logs

De dashboard Activity Log toont compacte gebeurtenissen. De Console Log popup
kan veel meer regels uit `bot.log` laden en filteren.

Belangrijke logbestanden:

| Bestand | Doel |
|---|---|
| `bot.log` | Volledige consolelog. |
| `data/trade_snapshots.json` | Entry snapshots voor correcte lokale entrytijd in statistics. |
| `data/trade_excursions.json` | MFE/MAE en giveback data. |
| `data/ai_baskets.json` | AI basket status en gesloten TP levels; wordt automatisch aangemaakt. |
| `data/cooldown_locks.json` | Cooldown state. |
| `data/last_trade_day.json` | Huidige botdag/reset state. |

## MT5 Account Wisselen

Je kunt MT5 login/server/path via Settings wijzigen. De bot probeert daarna de
MT5 sessie opnieuw te verbinden zonder een tweede trading loop te starten.

Account wisselen wordt geblokkeerd als er open posities zijn. Sluit eerst alle
posities voordat je naar een ander account gaat.

## Projectstructuur

```text
main.py                Trading loop, sessions, risk checks, startup
config.py              Runtime config uit .env
settings_schema.py     Instelbare strategy/regime/execution velden
symbol_manager.py      Per-symbol settings en exact broker-symbol handling
strategies/ai_chart.py AI Chart / AI Basket strategy
execution_engine.py    MT5 order placement en AI basket entries
trail_engine.py        TP tracking, break-even en runner trailing
pnl_guard.py           Open Profit Lock
daytime.py             Timezone, broker offset en trading-day reset helpers
dashboard.py           Flask API en dashboard routes
static/index.html      Classic dashboard
static/index_mobile.html Mobile dashboard
data/                  Persistente runtime data
.env                   Jouw lokale instellingen
.env.example           Voorbeeldconfiguratie
```

## Veilig Testen En Tunen

Aanbevolen workflow:

1. Start op een demo-account.
2. Gebruik een uniek `MAGIC` nummer.
3. Laat eerst minimaal een redelijke sample trades lopen.
4. Wijzig maar een of twee instellingen tegelijk.
5. Controleer Statistics op expectancy, profit factor, MFE/MAE, giveback en capture.
6. Kijk in Console Log waarom entries worden overgeslagen.
7. Maak een zip/back-up voordat je grote instellingen wijzigt.

Voor strakker tunen begin je meestal met:

- spread limits per symbool
- `MIN_SCORE` per symbool
- `MIN_LIQUIDITY` per symbool
- `AI_CHART_MIN_CONFIDENCE`
- `AI_MAX_SL_ATR`
- `AI_MAX_ENTRY_DIST_ATR`
- `TRAIL_TRIGGER`
- `TRAIL_STEP`
- session tijden
- portfolio max daily signals

## Veelvoorkomende Problemen

### MT5 / DISCONNECTED

Controleer login, password, server en `MT5_PATH`. Open MT5 handmatig en kijk of
het account echt verbonden is.

### Geen Trades

Controleer:

- trading session actief
- spread lager dan symboollimiet
- `PORTFOLIO_RISK_ENABLED` en risk limits
- `AI_CHART_MIN_CONFIDENCE`
- Symbol Manager waarden aanwezig
- Console Log skip-redenen

### Symbool Wordt Niet Herkend

Gebruik exact dezelfde naam als je broker in MT5 toont. `CL-OIL` blijft
bijvoorbeeld `CL-OIL`; de bot probeert oude `CL_OIL` aliases automatisch te
repareren als MT5 het exacte symbool beschikbaar heeft.

### Dashboardpoort Bezet

Wijzig `DASHBOARD_PORT` in Settings of `.env`, herstart daarna de bot en open
de nieuwe poort in je browser.

## Belangrijke Notities

- Nieuwe entries worden geblokkeerd buiten actieve sessions, maar open posities
  blijven beheerd.
- Spread filter blokkeert alleen nieuwe entries.
- De bot identificeert eigen posities via `MAGIC`.
- Settings worden naar `.env` geschreven.
- Symbol Manager schrijft `SYM_<SYMBOL>_*` waarden naar `.env`.
- Open Profit Lock sluit alleen positieve open trades als de ingestelde netto
  voorwaarden gehaald zijn.
- Test nieuwe instellingen eerst op demo.
