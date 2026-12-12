"""Writes to MongoDB Atlas. Duplicate _id / reference errors (code 11000) are ignored -> safe to re-run."""
from __future__ import annotations

import json

from pymongo import ASCENDING, MongoClient
from pymongo.database import Database
from pymongo.errors import BulkWriteError

from generator import settings

COLLECTIONS = ("transactions", "app_events")
INDEXES = {
    "transactions": [
        ([("updated_at", ASCENDING)], {"name": "ix_updated_at"}),                 # incremental extraction
        ([("reference", ASCENDING)], {"name": "ux_reference", "unique": True}),   # no duplicate payments
    ],
    "app_events": [
        ([("received_at", ASCENDING)], {"name": "ix_received_at"}),               # incremental extraction
    ],
}
DUPLICATE_KEY = 11000


def connect() -> tuple[MongoClient, Database]:
    client = MongoClient(settings.mongo_uri(), tz_aware=True, appname="tv-generator",
                         serverSelectionTimeoutMS=30_000)
    return client, client[settings.mongo_db_name()]


def setup(db: Database) -> None:
    """Replaces setup_collections.js. Unlike mongosh's runCommand, pymongo RAISES on failure."""
    for name in COLLECTIONS:
        validator = json.loads((settings.VALIDATOR_DIR / f"{name}.validator.json").read_text())
        opts = {"validator": validator, "validationLevel": "strict", "validationAction": "error"}
        if name in db.list_collection_names():
            db.command("collMod", name, **opts)
            action = "updated"
        else:
            db.create_collection(name, **opts)
            action = "created"
        o = next(db.list_collections(filter={"name": name}))["options"]
        ok = bool(o.get("validator")) and o.get("validationLevel") == "strict" and o.get("validationAction") == "error"
        print(f"mongo: {action} {name}: validator {'ENFORCED' if ok else 'NOT ENFORCED'}")
        if not ok:
            raise SystemExit(f"validator on {name} is not enforced")
        for keys, kw in INDEXES[name]:
            db[name].create_index(keys, **kw)
        print(f"mongo: {name} indexes = {[i['name'] for i in db[name].list_indexes()]}")


def insert_ignore_duplicates(collection, docs: list, chunk: int = 1000) -> int:
    inserted = 0
    for i in range(0, len(docs), chunk):
        part = docs[i:i + chunk]
        try:
            inserted += len(collection.insert_many(part, ordered=False).inserted_ids)
        except BulkWriteError as e:
            real = [err for err in e.details["writeErrors"] if err["code"] != DUPLICATE_KEY]
            if real:                  # anything other than "already there" is a real problem
                raise
            inserted += e.details["nInserted"]
    return inserted


def write_day(db: Database, batch) -> None:
    insert_ignore_duplicates(db.transactions, batch.transactions)
    insert_ignore_duplicates(db.app_events, batch.events)


def size_mb(db: Database) -> float:
    s = db.command("dbStats")
    return (s["dataSize"] + s["indexSize"]) / 1024**2


def reset(db: Database) -> None:
    for name in COLLECTIONS:      # delete documents, keep validators and indexes
        db[name].delete_many({})


def stats(db: Database) -> dict:
    by_status = {d["_id"]: d["n"] for d in db.transactions.aggregate(
        [{"$group": {"_id": "$status", "n": {"$sum": 1}}}, {"$sort": {"n": -1}}])}
    return {
        "transactions": db.transactions.estimated_document_count(),
        "app_events": db.app_events.estimated_document_count(),
        "tx_by_status": by_status,
        "size_mb": round(size_mb(db), 1),
    }
