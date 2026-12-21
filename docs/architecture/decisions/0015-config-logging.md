# ADR-0015: Configurazione centralizzata e logging strutturato

**Data**: 2026-12-20
**Stato**: Accettato
**Decisori**: [owner]

## Contesto

La configurazione era letta da `os.getenv()` in punti diversi del codice (main.py,
rest_client, ws_client, worker). Questo rendeva difficile sapere quali variabili
erano necessarie e impossibile validare la config all'avvio: errori come credenziali
mancanti o timeout malformati si manifestavano solo a runtime, potenzialmente a metà
di un loop. Inizialmente la configurazione era stata pensata come una `dataclass`
custom con `os.getenv()` nel `__post_init__`.

Il logging usava `logging.basicConfig()` in `main.py` con formato testuale fisso.
In produzione i log devono essere ingeriti da aggregatori (Loki, ELK, Datadog) che
richiedono JSON strutturato; in sviluppo la leggibilità del testo è preferibile. La
scelta doveva essere centralizzata e controllabile con un parametro.

## Decisione

### Configurazione — `pydantic-settings` in `core/config.py`

- `Settings` è un `BaseModel` frozen con 5 sezioni (`CoreSettings`, `RedisSettings`,
  `BitgetSettings`, `RateLimitSettings`, `QueueSettings`), ognuna con il proprio
  `env_prefix` (`""`, `"REDIS_"`, `"BITGET_"`, `"RATE_LIMIT_"`, `""`).
- `load_settings()` carica `.env` e valida al boot: campi required, `Literal`, range
  (`ge`/`le`), `pattern` regex, `SecretStr` per i secret.
- `Settings` è immutabile dopo il load (`frozen=True`).
- I secret sono `SecretStr`: non appaiono in log, repr, traceback; `.get_secret_value()`
  solo al punto di iniezione.
- `load_settings(_env_file=None)` per i test: salta la lettura del file `.env`.
- Type alias condivisi (PEP 695): `type Timeframe`, `type InstType`, `type LogLevel`.

### Logging — `core/logging_setup.py` con `configure(level, json_format, force)`

- Unico punto di configurazione del root logger. Nessun `logging.basicConfig()` sparso.
- `JsonFormatter` custom: serializza ogni LogRecord in una riga JSON (`ts` ISO 8601
  UTC, `level`, `logger`, `message`, `module`, `func`, `line`), più `exc`/`stack` se
  presenti e tutti gli `extra`. `ensure_ascii=False`.
- `_NOISY_LOGGERS` (`asyncio`, `websockets`, `aiohttp`, `redis`, `urllib3`) forzati
  a `WARNING`, indipendentemente dal livello root.
- `configure()` idempotente con `force=True` (rimuove handler esistenti).

### Ordine di bootstrap in `main.py`

1. `settings = load_settings()` — config validata
2. `configure(level=..., json_format=...)` — logging pronto
3. `logger = logging.getLogger(...)` — ora si può loggare
4. Creazione componenti con `settings` iniettato

Il blocco `__main__` cattura `ValidationError` da `load_settings()`, stampa messaggio
pulito su stderr (no traceback) e `sys.exit(1)`. Il contratto di `main()` è di
propagare l'eccezione (testabile in unit); la gestione utente è nel bootstrap umano.

## Alternative considerate

### Configurazione

1. **`dataclass` custom con `os.getenv()` in `__post_init__`** (idea iniziale):
   pro — nessuna dipendenza, controllo pieno. contro — boilerplate di lettura e
   coercizione (`int(os.getenv())` ovunque), validazione manuale verbosa, `SecretStr`
   da reimplementare, error reporting non strutturato (stringa vs `ValidationError`
   con `.errors()`). Scartata.
2. **`python-dotenv` + validazione manuale**: pro — dipendenza leggera. contro —
   stessi svantaggi del punto 1. Scartata.
3. **`dynaconf` / `environs`**: pro — alternativa matura. contro — meno integrato con
   `BaseModel`, `SecretStr` non nativo. Scartata.
4. **`pydantic-settings`** (scelta).

### Logging

1. **`logging.basicConfig()` in ogni entry point** (status quo): pro — zero setup.
   contro — configurazione duplicata, formati divergenti, difficile cambiare formato
   globale. Scartata.
2. **`dictConfig` da file esterno (YAML/JSON)**: pro — dichiarativo, standard Python.
   contro — file in più da mantenere, overkill per logger root singolo, `dictConfig`
   non supporta JSON senza custom formatter. Scartata.
3. **`structlog` / `loguru`**: pro — feature avanzate. contro — dipendenza pesante,
   API diverse da `logging` standard (compatibilità con librerie che usano `logging`).
   Scartata.
4. **`configure()` con formatter parametrizzato** (scelta).

## Conseguenze

**Positive**:

- Fail-fast al boot: config invalida → `ValidationError` con `.errors()` strutturato.
- Config tipizzata: nessun `os.getenv()` sparso.
- `SecretStr`: secret mai in log/repr/traceback.
- Log JSON in produzione, testo in sviluppo, con un solo parametro (`LOG_JSON`).
- Testabile: `load_settings(_env_file=None)`, `configure(json_format=...)`,
  `settings=...` iniettato in `main()`, `configure_logging=False` per non toccare
  il root logger nei test.
- Log di terze parti controllati senza toccare il loro codice (`_NOISY_LOGGERS`).
- Type alias (`Timeframe`, `InstType`) riusabili, evitano warning Pylance su
  `str` → `Literal`.

**Negative**:

- Dipendenza aggiuntiva: `pydantic-settings` (porta `pydantic`/`pydantic-core`,
  già transitivi).
- Ordine di bootstrap vincolato (`load_settings()` → `configure()` → componenti).
- `configure()` modifica stato globale del root logger: i test devono passare
  `configure_logging=False` o `configure(force=True)`.

**Neutre**:

- Formato JSON "flat": chi vuole nested usa `extra={"ctx": {...}}` esplicito.
- `_RESERVED_ATTRS` va aggiornato se Python aggiunge nuovi attributi al LogRecord.

## Riferimenti

- Moduli: `core/config.py`, `core/logging_setup.py`, `exchanges/bitget/main.py`
- Test: `tests/unit/core/test_config.py`, `tests/unit/core/test_logging_setup.py`,
  `tests/unit/exchanges/bitget/test_main.py`
- Guide: `docs/guides/deployment.md` §"Configurazione e Logging"
- ADR correlati: ADR-0005 (composizione), ADR-0010 (lifecycle bootstrap)
- Dipendenze: `pydantic-settings==2.16.4`
- Python: 3.12+ (PEP 695 type alias)
