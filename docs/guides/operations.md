# Operations — Ispezione Redis e comandi operativi

> Guida operativa per ispezionare Redis, eseguire comandi nei container e monitorare l'ingestion in esecuzione. Non è documentazione di design:
> per l'architettura vedi `docs/guides/ingestion.md`.

## 1. Comandi Docker di base

### Eseguire un comando in un container attivo

```bash
docker exec -it <nome_container> <comando>
```

Esempi:

```bash
# Shell interattiva nel container del bot
docker exec -it pipster_bot bash

# Log in tempo reale del container di ingestion
docker compose logs -f ingestion

# Log del container dev (bot)
docker compose logs -f bot
```

### Riavviare un container

```bash
docker restart pipster_bot
docker restart pipster_ingestion
```

> ⚠️ `docker restart` invia `SIGTERM`, attende `stop_grace_period` (30s), poi `SIGKILL`.
> Se il worker non chiude in 30s, il container viene terminato con la forza. Vedi ADR-0010 (lifecycle) e `deployment.md`.

## 2. Ispezione Redis — 4 metodi

### Metodo 1 — `docker exec` interattivo (consigliato)

Accedi direttamente alla CLI di Redis dentro il container.

```bash
# Shell interattiva (DB 15 per i test, DB 0 per produzione — vedi §4)
docker exec -it pipster_redis redis-cli -n 15

# Comando singolo in riga (senza entrare nella shell)
docker exec -it pipster_redis redis-cli -n 15 HGETALL live:market:spot:BTCUSDT:1m
docker exec -it pipster_redis redis-cli -n 15 XREVRANGE stream:market:spot:BTCUSDT:1m + - COUNT 3
```

### Metodo 2 — Container temporaneo (se Redis non espone le porte all'host)

Utile se Redis è in una rete Docker privata senza `ports:` mappate sull'host.

```bash
docker run --rm -it --network <nome_rete_docker> redis:alpine \ redis-cli -h <nome_service_redis> -p 6379 -n 15
```

### Metodo 3 — Da host locale (se la porta 6379 è mappata)

Se `docker-compose.yml` espone `ports: - "6379:6379"` e hai `redis-cli` installato sull'host:

```bash
redis-cli -h localhost -p 6379 -n 15
```

### Metodo 4 — Script monoriga via Python (dal container app)

Ispezione dal punto di vista dell'applicazione Python:

```bash
docker exec -it pipster_bot python -c "
import redis, os
r = redis.Redis(host=os.getenv('REDIS_HOST', 'localhost'), port=6379, db=15)
print(r.hgetall('live:market:spot:BTCUSDT:1m'))
"
```

## 3. Cheatsheet comandi `redis-cli`

### Verifica chiavi e tipo dati

```redis
# Elenca tutte le chiavi (attenzione in prod: O(N), usa SCAN in produzione)
KEYS candle:*
KEYS stream:market:*

# Tipo di struttura
TYPE live:market:spot:BTCUSDT:1m
TYPE stream:market:spot:BTCUSDT:1m
```

### Candela live (Hash)

```redis
# Tutti i campi della candela in formazione
HGETALL live:market:spot:BTCUSDT:1m

# Solo alcuni campi
HMGET live:market:spot:BTCUSDT:1m close volume_quote timestamp
```

### Candele chiuse (Stream)

```redis
# Conta quante candele chiuse sono salvate
XLEN stream:market:spot:BTCUSDT:1m

# Ultime N candele (dalla più recente)
XREVRANGE stream:market:spot:BTCUSDT:1m + - COUNT 5

# Prime N candele (dalla più vecchia)
XRANGE stream:market:spot:BTCUSDT:1m - + COUNT 5

# Leggi il primo elemento (per test idempotenza XADD)
XRANGE stream:market:spot:BTCUSDT:1m - + COUNT 1
```

### Debug in tempo reale

```redis
# Traccia OGNI comando ricevuto da Redis (impatta le performance: solo dev)
MONITOR
```

### Operazioni distruttive

```redis
# ⚠️ Cancella l'intero database corrente (rispetta -n <db>)
FLUSHDB

# ⚠️ Cancella TUTTI i database (ignora -n)
FLUSHALL
```

> ⚠️ **Mai `FLUSHALL` in produzione.** Verifica prima il DB con `-n <db>`.
> I test usano DB 15; la produzione usa DB 0 (default di `REDIS_DB`).

## 4. Database Redis — quale DB usa cosa

| DB  | Uso                                |
| --- | ---------------------------------- |
| 0   | Produzione (default di `REDIS_DB`) |
| 15  | Test (isolamento suite)            |

Il DB si imposta con `REDIS_DB` in `.env` (vedi `configuration.md`) o con `-n <db>` in `redis-cli`.

## 5. Ottimizzazione memoria (host Linux)

Se Redis gira su host Linux (non in container), aggiungi questa riga per evitare warning di `overcommit` durante i salvataggi RDB:

```bash
echo 'vm.overcommit_memory = 1' | sudo tee -a /etc/sysctl.conf
sudo sysctl -p
```

Motivo: Redis esegue `fork()` per lo snapshot. Con `overcommit_memory=0` il kernel può rifiutare l'allocazione, causando il fallimento del salvataggio.

## 6. Riferimenti

- `docs/guides/ingestion.md` — modello dati (stream vs hash, chiavi)
- `docs/guides/deployment.md` — Docker, UID/GID, persistenza
- ADR-0010 — lifecycle, graceful shutdown, stop_grace_period
