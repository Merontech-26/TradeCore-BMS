"""Local, versioned address suggestions. Free text remains available for missing streets."""
import json
from functools import lru_cache
from pathlib import Path

@lru_cache(maxsize=1)
def locations():
    return json.loads((Path(__file__).parent / "data" / "tanzania_locations.json").read_text(encoding="utf-8"))

def validate_location(region, district, ward, street):
    districts = locations().get(region)
    if districts is None or district not in districts:
        return False
    wards = districts[district]
    if ward and ward not in wards:
        return False
    if len(street) > 100:
        return False
    return True
