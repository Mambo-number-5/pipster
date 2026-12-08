# ADR-0011: Persistenza dello hot layer Redis

**Data**: 2026-11-14
**Stato**: Accettato
**Decisori**: [owner]

## Contesto

Redis Streams è l'hot layer dell'ingestion engine: riceve ogni candela chiusa (stream) e ogni candela in formazione (hash).
Senza persistenza esplicita, i dati vivono solo in RAM e si perdono a ogni riavvio del container. L'immagine `redis/redis-stack-server` ha di default `save 3600 1` (RDB ogni 60 minuti se almeno una modifica) e AOF disabilitato.
Durante il primo avvio end-to-end dell'ingestion, un riavvio del container ha mostrato la perdita completa dello stato, rendendo necessario introdurre la persistenza prima di un uso continuativo del worker. La decisione era già prevista in una fase successiva del progetto; viene anticipata per necessità operativa.

## Decisione

Configurare Redis con **AOF + RDB** simultaneamente:

- `--appendonly yes --appendfsync everysec`: durabilità a ogni scrittura (perdita massima ~1s in caso di crash), log append-only su `/data/appendonlydir/` (Redis 7+).
- `--save 60 1000`: snapshot RDB ogni 60s se almeno 1000 modifiche.

Al boot, Redis carica prima l'AOF (più recente) e ignora l'RDB se l'AOF esiste. L'RDB serve come snapshot di recupero se l'AOF si corrompe.

Il volume `redis_data` è montato su `/data` e sopravvive a `docker compose down` (ma non a `down -v`).

### Configurazione tramite `REDIS_ARGS`, non `command:`

L'immagine `redis/redis-stack-server` **ignora il `command:` di Docker Compose**:
l'entrypoint dell'immagine esegue `redis-stack-server` con una configurazione interna che include `bind 127.0.0.1`, e i parametri di override vanno passati tramite la variabile d'ambiente `REDIS_ARGS`.

Un `command:` custom produce due effetti indesiderati:

1. **Bind su loopback**: senza `--bind 0.0.0.0`, Redis accetta solo connessioni da `127.0.0.1`. L'healthcheck (`redis-cli ping` dentro il container) passa perché usa il loopback, ma le connessioni dagli altri container della rete Docker (es. `pipster_bot`, `pipster_ingestion`) ricevono `Connection reset by peer`. È il sintomo osservato durante i test.
2. **Moduli disabilitati**: passare un `command:` disabilita il caricamento automatico dei moduli Redis Stack (RedisJSON, RediSearch).

Configurazione corretta nel `docker-compose.yml`:

```yaml
redis:
  image: redis/redis-stack-server:latest
  environment:
    REDIS_ARGS: >-
      --bind 0.0.0.0
      --protected-mode no
      --appendonly yes
      --appendfsync everysec
      --save 60 1000
```

Nessun `command:`. Con `--bind 0.0.0.0`, `protected-mode no` è ridondante (si disattiva automaticamente), ma è incluso per chiarezza.

## Alternative considerate

1. **RDB only** (default): perdita fino a 60 minuti, inaccettabile per ingestion continua. Scartata.
2. **AOF only**: durabilità equivalente, ma boot più lento (replay completo del log) e file più grande. Scartata: l'RDB periodico compensa.
3. **Nessuna persistenza** (Redis come cache volatile, cold layer come source of truth): valida solo quando il cold layer sarà operativo e il contenuto di Redis sarà ricostruibile. Oggi non esiste cold layer, quindi Redis è l'unica copia. Scartata per ora, rivalutabile in futuro.
4. **Snapshot esterni periodici** (job che esporta su object storage): complementare al cold layer, non sostitutivo. Scartata.

## Conseguenze

**Positive**:

- i dati sopravvivono ai riavvii del container;
- disaster recovery elementare (basta il volume);
- coerenza tra restart e warm-up (il gap fill riparte dal timestamp corretto).

**Negative**:

- latenza di scrittura +~0.5ms per `fsync everysec`;
- crescita del disco su `/data` (l'AOF viene riscritto periodicamente da Redis);
- primo boot dopo un crash può richiedere secondi per il replay;
- Il `command:` non va usato con `redis/redis-stack-server`: i parametri di configurazione vivono in `REDIS_ARGS`. Vedi §Decisione.

**Neutre**:

- il cold layer resta necessario per la persistenza a lungo termine oltre la finestra `MAXLEN` dello stream.
- La configurazione Redis è locale al container, non cambia il codice applicativo.

## Riferimenti

- Moduli: `docker-compose.yml` (servizio `redis`)
- Guide: `docs/guides/ingestion.md` §4 (modello dati in Redis)
- ADR correlati: ADR-0002 (sliding window), ADR-0010 (lifecycle worker)
- Documentazione esterna: [Redis persistence](https://redis.io/docs/management/persistence/)
- Configurazione immagine: [redis-stack-server](https://github.com/redis-stack/redis-stack)
