"""Private daily report: python backend/qa_usage.py [YYYY-MM-DD]. Requires Mongo access."""

import argparse
import asyncio
import hashlib
from datetime import date, datetime, time, timedelta, timezone

from services.auth import _db
from services.qa_audit import AUDIT
from services.qa_profiles import PROFILES


BUENOS_AIRES = timezone(timedelta(hours=-3))


def daily_pipeline(day):
    start = datetime.combine(day, time.min, tzinfo=BUENOS_AIRES)
    return [
        {"$match": {"created_at": {"$gte": start, "$lt": start + timedelta(days=1)}}},
        {"$group": {
            "_id": "$profile_id",
            "operations": {"$sum": 1},
            "input": {"$sum": "$input_tokens"},
            "output": {"$sum": "$output_tokens"},
            "tokens": {"$sum": "$total_tokens"},
            "incomplete": {"$sum": {"$cond": ["$usage_complete", 0, 1]}},
        }},
        {"$lookup": {"from": PROFILES, "localField": "_id", "foreignField": "_id", "as": "profile"}},
        {"$project": {"operations": 1, "input": 1, "output": 1, "tokens": 1, "incomplete": 1,
                      "name": {"$concat": [{"$first": "$profile.first_name"}, " ", {"$first": "$profile.last_name"}]}}},
        {"$sort": {"name": 1, "_id": 1}},
    ]


async def report(day):
    print(f"Consumo del {day} (Buenos Aires) por perfil declarado")
    print("Perfil\tNombre\tOperaciones\tEntrada\tSalida\tTotal\tMediciones incompletas")
    tokens = incomplete = 0
    async for row in _db()[AUDIT].aggregate(daily_pipeline(day)):
        # Distinguish homonyms without printing the database identifier.
        label = hashlib.sha256(row["_id"].encode()).hexdigest()[:8]
        print(label, row["name"] or "Sin nombre", row["operations"], row["input"],
              row["output"], row["tokens"], row["incomplete"], sep="\t")
        tokens += row["tokens"]
        incomplete += row["incomplete"]
    print(f"Total registrado: {tokens} tokens. Operaciones con consumo incompleto: {incomplete}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fecha", nargs="?", type=date.fromisoformat, default=datetime.now(BUENOS_AIRES).date())
    asyncio.run(report(parser.parse_args().fecha))
