import math
from ipaddress import ip_address
from pathlib import Path
from zoneinfo import ZoneInfo

import maxminddb
from tzfpy import get_tz


def _name(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    names = value.get("names")
    name = names.get("en") if isinstance(names, dict) else None
    return name if isinstance(name, str) and name.strip() else None


def _coordinate(value: object, limit: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and abs(value) <= limit else None


class GeoLocator:
    allow_ipv6 = False

    def __init__(self, path: Path | None):
        self.reader = maxminddb.open_database(str(path)) if path is not None else None
        if self.reader is not None and self.reader.metadata().database_type != "DBIP-City-Lite":
            self.reader.close()
            raise ValueError("CHAT_GEOIP_DATABASE wajib berupa database DB-IP City Lite MMDB")

    def close(self) -> None:
        if self.reader is not None:
            self.reader.close()

    def lookup(self, address: str) -> dict[str, object]:
        ip = ip_address(address)
        if ip.version != 4 and not self.allow_ipv6:
            return {"status": "unsupported"}
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            return {"status": "non_public"}
        if self.reader is None:
            return {"status": "not_configured"}
        record = self.reader.get(str(ip))
        if not isinstance(record, dict):
            return {"status": "not_found"}
        location = record.get("location")
        location = location if isinstance(location, dict) else {}
        latitude = _coordinate(location.get("latitude"), 90)
        longitude = _coordinate(location.get("longitude"), 180)
        zone = location.get("time_zone")
        if not isinstance(zone, str) or not zone:
            zone = get_tz(longitude, latitude) if longitude is not None and latitude is not None else None
        if zone:
            ZoneInfo(zone)
        subdivisions = record.get("subdivisions")
        region = _name(subdivisions[0]) if isinstance(subdivisions, list) and subdivisions else None
        city, country = _name(record.get("city")), _name(record.get("country"))
        if not any((city, region, country)):
            return {"status": "not_found"}
        return {
            "status": "available", "city": city, "region": region, "country": country,
            "latitude": latitude, "longitude": longitude, "timezone": zone or None,
            "source": "DB-IP", "database_epoch": self.reader.metadata().build_epoch,
        }
