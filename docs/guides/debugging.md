# Debugging — VS Code, debugpy, routine di attach in Docker

> Guida per debuggare il bot e i test dentro i container, e per gestire il debugger in ambienti asincroni e multiprocesso.

## 1. Setup: debugpy nel container

Il container `bot` (dev) espone la porta 5678 su cui il debugger si aggancia:

```yaml
# docker-compose.override.yml
bot:
  ports:
    - "5678:5678"
  command: sleep infinity
```

Per avviare il debug, il comando si lancia manualmente dentro il container (o si cambia il `command` in override). La formula base:

```bash
python -Xfrozen_modules=off -m debugpy --listen 0.0.0.0:5678 --wait-for-client <file>
```

- `-Xfrozen_modules=off` — necessario in Python 3.11+ per permettere al debugger di entrare nei moduli interni (frozen).
- `--listen 0.0.0.0:5678` — ascolta su tutte le interfacce del container (la porta è mappata sull'host da compose).
- `--wait-for-client` — blocca l'esecuzione alla riga zero finché il client (VS Code) non si aggancia. Senza questo, il debugger si attacca quando il processo è già andato avanti.

## 2. Cheat sheet: comandi di debug da incollare nell'override

Ricorda: `--wait-for-client` blocca tutto finché non premi F5.

### Avvio standard del bot

```yaml
command: python -Xfrozen_modules=off -m debugpy --listen 0.0.0.0:5678 --wait-for-client -m exchanges.bitget.main
```

### Eseguire un modulo di test (unittest)

```yaml
command: python -Xfrozen_modules=off -m debugpy --listen 0.0.0.0:5678 --wait-for-client -m unittest tests.unit.core.test_queue
```

### Eseguire un singolo metodo

```yaml
command: python -Xfrozen_modules=off -m debugpy --listen 0.0.0.0:5678 --wait-for-client -m unittest tests.unit.core.test_queue.TestBoundedMessageQueue.test_put_timeout
```

### Eseguire un file di test come script

```yaml
command: python -Xfrozen_modules=off -m debugpy --listen 0.0.0.0:5678 --wait-for-client tests/unit/core/test_queue.py
```

**Perché queste varianti?**

- `-m unittest` evita di dover inserire il blocco `if __name__ == "__main__":` in ogni file. Python cerca automaticamente i metodi `test_*`.
- `tests.unit.core.test_queue` (punti) è necessario con `-m`: Python tratta il file come modulo di pacchetto.
- `tests/unit/core/test_queue.py` (slash) si usa quando lanci il file come script.

## 3. Il problema del "secondo avvio" (modalità attach)

Quando ti agganci a un container con `request: attach`, lo Stop di VS Code **disconnette solo l'interfaccia grafica**.
**Non uccide il processo Python**dentro Docker. Se il codice contiene cicli infiniti o task `asyncio` (come `BaseIngestionWorker.run()`), questi **continuano a girare in background**.

Scenario tipico:

1. **Primo F5**: container vergine, `--wait-for-client` blocca Python. Il debugger si aggancia, esegue il warm-up, entra nel loop live.
2. **Shift+F5** (disconnessione): il debugger si stacca, Python continua il loop infinito dentro Docker.
3. **Secondo F5**: il debugger si riaggancia, ma Python è già nel loop. I breakpoint di warm-up non scattano (già passati), i log del terminale si sfasano.

## 4. Routine corretta di debug

Per testare modifiche o rieseguire il flusso dall'inizio (incluso il warm-up):

1. **Uccidi il processo fantasma** (riavvia il container):

```bash
 docker restart pipster_bot
```

Il container si riavvia e si blocca alla riga zero in attesa del client.

2. **Aggancia il debugger**: premi F5 su VS Code (configurazione `Python: Docker Debug`).

3. **Tieni un terminale separato per i log**:

```bash
 docker logs -f pipster_bot
```

La console di debug di VS Code può perdere `print()` asincroni per via dei buffer TCP. Per la certezza matematica dell'output in tempo reale, usa `docker logs -f`.

## 5. Debug dell'asincrono: attenzione allo Step Over

**Evita lo Step Over (F10) sugli `await`.** Nelle librerie di rete (come il client WS), fare il passo singolo su un `await` rilascia il controllo all'event loop. Se nel frattempo scattano timeout o ping di sottofondo, il debugger perde il filo e l'esecuzione "scappa".

**Strategia**: metti un breakpoint sulla riga _successiva_ all'operazione asincrona e premi **Continua (F5)** invece di avanzare a passi.

## 6. Debug multiprocesso (`multiprocessing`)

Di default, il debugger di VS Code si aggancia solo al processo padre.
I figli generati da `multiprocessing` nascono in un angolo cieco: le loro eccezioni (es. `TypeError` sui dati dello stream) vengono inghiottite.

**Soluzione**: abilita il tracciamento dei sottoprocessi in `.vscode/launch.json`:

```json
{
  "version": "0.2.0",
  "configurations": [
    {
      "name": "Python: Debug Stress Test",
      "type": "python",
      "request": "launch",
      "program": "${file}",
      "console": "integratedTerminal",
      "justMyCode": true,
      "subProcess": true
    }
  ]
}
```

`"subProcess": true` consente al debugger di agganciarsi in automatico ai worker figli. Dal pannello Call Stack puoi selezionare il processo attivo,oppure usare breakpoint condizionali (es. `self.worker_name == "worker_node_0"`)
per non far saltare il cursore tra i worker concorrenti.

## 7. Gestione dei processi in `multiprocessing`

Nel codice di stress test (e in generale con `multiprocessing`), servono
**entrambi** i metodi per un ciclo di vita corretto:

- **`process.terminate()`** (asincrono): invia `SIGTERM` a livello OS. Il codice principale lancia il comando e passa subito alla riga successiva, senza attendere la transizione di stato del figlio.
- **`process.join()`** (sincrono): blocca finché il figlio non ha terminato cleanup, rilasciato memoria e chiuso descrittori di file.

**Perché usarli insieme**: con solo `terminate()`, il genitore può chiudersi prima del figlio, lasciandolo in stato **zombie** (processo morto che occupa ancora uno slot nella tabella del kernel). `join()` garantisce il "reaping" (raccolta del codice di uscita) e ripulisce il sistema operativo.

## 8. Riferimenti

- `docs/guides/operations.md` — comandi Docker e Redis
- `docs/guides/worker-pattern.md` — consumer groups, PEL, DLQ
- `tests/stress/worker_scalability.py` — stress test multiprocesso
- ADR-0010 — lifecycle, graceful shutdown
