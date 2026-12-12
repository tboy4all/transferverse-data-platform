"""Paths, .env values and YAML config loading: one place, so nothing is hard-coded elsewhere."""
from __future__ import annotations

import os
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
GEN_DIR = ROOT / "generator"
CONFIG_DIR = GEN_DIR / "config"
VALIDATOR_DIR = GEN_DIR / "mongo" / "validators"
SCHEMA_SQL = GEN_DIR / "sql" / "schema.sql"
CHECKPOINT = ROOT / "data" / "generator_checkpoint.json"   # data/ is git-ignored

load_dotenv(ROOT / ".env")


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"Missing {name} in .env (see .env.example)")
    return value


def load_yaml(name: str) -> dict:
    with open(CONFIG_DIR / name, encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_config() -> dict:
    return {
        "sim": load_yaml("simulation.yaml"),
        "fees": load_yaml("fees.yaml"),
        "kyc": load_yaml("kyc_limits.yaml"),
    }


def postgres_kwargs() -> dict:
    """Admin connection: the generator WRITES (the extractor will use tv_extractor, read-only)."""
    return {
        "host": require_env("SUPABASE_DB_HOST"),
        "port": int(os.environ.get("SUPABASE_DB_PORT", "5432")),
        "dbname": os.environ.get("SUPABASE_DB_NAME", "postgres"),
        "user": require_env("SUPABASE_DB_USER"),
        "password": require_env("SUPABASE_DB_PASSWORD"),
        "sslmode": "require",
        "connect_timeout": 20,
        "application_name": "tv-generator",
    }


def mongo_uri() -> str:
    return require_env("MONGO_URI")


def mongo_db_name() -> str:
    return os.environ.get("MONGO_DB", "transferverse")
