"""Standard token price estimates. Each adapter supplies its model ID and token counts."""
import hashlib
import json
import math
from pathlib import Path

from .records import Call

_tables = {}
error = None


def table(runtime):
    if runtime not in _tables:
        path = Path(__file__).resolve().parents[2] / "config" / "agents" / runtime / "model_pricing.json"
        _tables[runtime] = PriceTable(path)
    return _tables[runtime]


def reload_rates():
    global error
    for prices in _tables.values():
        prices.reload()
    error = "; ".join(str(p.path) + ": " + p.error for p in _tables.values() if p.error) or None


def failures():
    return [(p.path, p.error) for p in _tables.values() if p.error]


def _validate(row):
    for key in ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h", "cache_write_30m"):
        if key.startswith("cache_write") and key not in row:
            continue
        value = row[key]
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError(f"invalid {key} rate")
    for key in ("long", "from_2027"):
        if key in row:
            _validate(row[key])
    if "long" in row and type(row.get("over_tokens")) is not int:
        raise ValueError("missing context length threshold")


class PriceTable:
    def __init__(self, path):
        self.path = path
        self.data = {"version": None, "rates_date": None, "models": {}}
        self.error = None
        self.revision = None
        self.reload()

    def reload(self):
        try:
            raw = self.path.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            if digest == self.revision:
                return
            data = json.loads(raw)
            for rates in data["models"].values():
                _validate(rates)
            self.data.update(models=data["models"], version=data.get("version"), rates_date=data.get("rates_date"))
            self.revision, self.error = digest, None
        except (OSError, ValueError, AttributeError, TypeError, KeyError) as exc:
            self.data.update(models={}, version=None, rates_date=None)
            self.revision, self.error = "invalid", str(exc)

def estimate(prices: PriceTable, call: Call, model: str) -> float | None:
    """Estimated USD for a call, from the configured model rates; None for a model it doesn't list."""
    p = prices.data["models"].get(model)
    if p is None:
        return None
    if "from_2027" in p and call.at[:10] >= "2027-01-01":
        p = p["from_2027"]
    if "long" in p and call.fresh + call.cache_read + call.cache_write > p["over_tokens"]:
        p = p["long"]
    w5 = p.get("cache_write_5m", p.get("cache_write_30m", p["input"]))
    w1 = p["cache_write_1h"] if p.get("cache_write_1h") is not None else p["input"]
    if call.cache_write_5m is not None and call.cache_write_1h is not None:
        write = (call.cache_write_5m * w5 + call.cache_write_1h * w1) / 1e6
    else:
        write = call.cache_write * w5 / 1e6
    return (call.fresh * p["input"] + call.output * p["output"] + call.cache_read * p["cache_read"]) / 1e6 + write
