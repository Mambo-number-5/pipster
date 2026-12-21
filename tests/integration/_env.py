# tests/integration/_env.py
"""Env helpers per integration test (Redis reale)."""
import os

def redis_host() -> str:
    return os.getenv("REDIS_HOST", "localhost")

def redis_port() -> int:
    return int(os.getenv("REDIS_PORT", 6379))

def redis_db_test() -> int:
    return int(os.getenv("REDIS_TEST_DB", "15"))

def socket_timeout() -> float:
    return float(os.getenv("REDIS_SOCKET_TIMEOUT", 5.0))

def socket_connect_timeout() -> float:
    return float(os.getenv("REDIS_SOCKET_CONNECT_TIMEOUT", 5.0))