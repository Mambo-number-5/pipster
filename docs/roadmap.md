# Roadmap

> Documento vivo. Aggiornato a ogni milestone.
> Decisioni architetturali: `docs/architecture/decisions/`.
> Piani dettagliati dei task: `docs/plan/`.
> Ragionamento di supporto ed evoluzione prevista: §Note di evoluzione (sotto).

## Fase A — MVP Ingestion (in corso)

- [x] Client WS asincrono (routing, throttle, unsubscribe, login) — A2
- [x] Client REST asincrono — A1
- [x] Rate limiter distribuito (ADR-0002, ADR-0004, ADR-0005)
- [x] Hardening rate limiter (fallback atomici, A13)
- [x] Worker asincrono con dependency injection — A3, A4
- [x] Debug end-to-end — A5
- [x] Graceful shutdown (SIGTERM/SIGINT) — A6
- [x] Logging strutturato JSON — A7
- [ ] Healthcheck container — A8
- [x] Config centralizzata (pydantic-settings) — A9
- [x] Test unitari e di integrazione (continuo — tutti i moduli) — A10, A11
- [x] ADR e README aggiornati — A12
- [x] Contract test WS kline (D6 avviato)
- [x] `HttpStatusError` nel transport (body accessibile al chiamante) — A14
- [ ] Worker per liquidazioni — A15
- [ ] WS: gestione subscribe rifiutate/confermate — A17
- [ ] Batch push via Redis pipeline — A18
- [ ] Circuit breaker API Bitget — A19

## Fase B — MVP in produzione

- [ ] Deploy su ambiente demo Bitget — B1
- [ ] Test 7 giorni su BTCUSDT spot — B2
- [ ] Correzione bug emersi — B3

## Fase C — Scalabilità e osservabilità

- [x] Backpressure (coda bounded) — C1, ADR-0013
- [ ] Multi-simbolo sullo stesso worker — C2
- [ ] Consumer group Redis — C3
- [ ] Metriche Prometheus — C4
- [ ] Dashboard Grafana — C5
- [ ] Alerting — C6
- [ ] Test di carico — C7
- [x] Circuit breaker sul rate limiter — C8

## Fase D — Cold layer e produzione avanzata

- [ ] Cold layer (Parquet/S3/MinIO) — D1
- [x] CI/CD — D2 (in corso, parallelo a Fase A)
- [ ] Secret management — D3
- [ ] Dead letter stream per candele corrotte — D4
- [x] Backup Redis (AOF/RDB) — D5
- [x] Contract testing Bitget — D6 (in corso: WS kline ✅, REST ✅)
- [ ] Documentazione sito (MkDocs/Sphinx) — D7

## Dopo l'ingestion

- Risk Manager
- Order Executor
- Backtesting
- Monitoring avanzato

## Opzionali (post-MVP)

- Multi-exchange (Bybit, Binance) — O1
- SBE — O2
- Dynamic throttling adattivo — O3
- Canali liquidazione futures — O5
- Order book WS — O6
- Redis Cluster — O7
- Orchestrazione multi-worker su Kubernetes — D+

---

## Note di evoluzione

**Pattern di scoperta worker** (contesto: ADR-0004)

| Fase | Pattern                                                | Fonte di verità         |
| ---- | ------------------------------------------------------ | ----------------------- |
| A/B  | Config obbligatoria (`RATE_LIMIT_EXPECTED_WORKERS`)    | `.env`                  |
| C    | Lease-based (worker pubblicano lease con TTL su Redis) | Redis + fallback config |
| D+   | Service discovery (K8s API), se adottato               | K8s + fallback lease    |

**Safety factor del fallback locale** (contesto: ADR-0004)

- Oggi: `0.8`
- Quando il circuit breaker sarà operativo: `0.9` (il degraded mode diventa più raro)

Entrambe le evoluzioni saranno oggetto di ADR dedicati al momento
dell'implementazione. Il "quando" è in questa roadmap; il "cosa" e il "perché" sono negli ADR.
