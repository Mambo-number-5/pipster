#!/usr/bin/env bash

# Configurazione di default
CONTAINER="${REDIS_CONTAINER:-pipster_redis}"
ACTION="${1:-live}"
SYMBOL="${2:-BTCUSDT}"
TF="${3:-1m}"
DB="${4:-0}"
TYPE="${5:-spot}"
TYPE="${TYPE,,}"          # ← normalizza a lowercase (bash 4+)

KEY_LIVE="live:market:${TYPE}:${SYMBOL}:${TF}"
KEY_STREAM="stream:market:${TYPE}:${SYMBOL}:${TF}"

case "$ACTION" in
  live)
    echo "🔍 [DB $DB] Hash Live: $KEY_LIVE"
    docker exec -t "$CONTAINER" redis-cli -n "$DB" HGETALL "$KEY_LIVE"
    ;;
  stream)
    echo "📊 [DB $DB] Stream: $KEY_STREAM"
    echo -n "   XLEN: "
    docker exec -t "$CONTAINER" redis-cli -n "$DB" XLEN "$KEY_STREAM"
    echo "   Ultime 5 candele:"
    docker exec -t "$CONTAINER" redis-cli -n "$DB" XREVRANGE "$KEY_STREAM" + - COUNT 5
    ;;

  keys)
    echo "🔑 [DB $DB] Chiavi market presenti:"
    docker exec -t "$CONTAINER" redis-cli -n "$DB" KEYS "stream:market:*"
    docker exec -t "$CONTAINER" redis-cli -n "$DB" KEYS "live:market:*"
    ;;

  len)
    echo "📏 [DB $DB] XLEN: $KEY_STREAM"
    docker exec -t "$CONTAINER" redis-cli -n "$DB" XLEN "$KEY_STREAM"
    ;;
  watch)
    echo "👀 Monitoring live di $KEY_LIVE (Ctrl+C per uscire)..."
    watch -n 1 "docker exec -t $CONTAINER redis-cli -n $DB HGETALL $KEY_LIVE"
    ;;
  cli)
    docker exec -it "$CONTAINER" redis-cli -n "$DB"
    ;;
  info)
    echo "ℹ️ [DB $DB] Informazioni Stream: $KEY_STREAM"
    docker exec -t "$CONTAINER" redis-cli -n "$DB" XINFO STREAM "$KEY_STREAM"
    echo ""
    echo "💾 [DB $DB] Memoria occupata:"
    docker exec -t "$CONTAINER" redis-cli -n "$DB" MEMORY USAGE "$KEY_STREAM"
    ;;
  *)
    echo "Uso: $0 [live|stream|len|watch|keys|info|cli] [SYMBOL] [TIMEFRAME] [DB] [TYPE]"
    echo "  DB default: 0 (produzione). I test usano 15."
    echo "  TYPE: spot | futures (lowercase)"
    echo "Esempio: $0 stream BTCUSDT 1m 0 spot"
    ;;
esac