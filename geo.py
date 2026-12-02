"""Which country an IP address is in, from DB-IP's free Country Lite database, offline.

The database ships with the server (vendor/, gzipped) and is read into memory once, so a lookup is
a local call: no IP address ever leaves the server. Only the two-letter ISO code is kept, never the
address. DB-IP Country Lite is CC BY 4.0 (https://db-ip.com); the page credits it.

To update: download the month's dbip-country-lite-YYYY-MM.mmdb.gz from
https://db-ip.com/db/download/ip-to-country-lite, check its SHA1 against the one on that page
(`gunzip -c file | sha1sum`), put it in vendor/, and change DBIP_FILE and DBIP_SHA256.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import ipaddress
import re
from pathlib import Path

import maxminddb

# Downloaded 2026-12-02 (DB-IP build of 2026-12-01). sha256 of the unpacked .mmdb; DB-IP publishes
# its SHA1, 4b021e5c70e810a04ef3eee0eafe85b4b232dd9c, which matched.
DBIP_FILE = Path(__file__).resolve().parent / "vendor" / "dbip-country-lite-2026-12.mmdb.gz"
DBIP_SHA256 = "83d74f5ddede7aa8a842e4025318f5428e06db969593a9210b92c80b17c09c1d"
COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
NOT_COUNTRIES = frozenset({"ZZ", "XX", "EU", "AP"})  # unknown, or a region rather than a country


class CountryLookup:
    """ip -> ISO 3166 alpha-2 code, or None (private, unknown, malformed). Never raises on lookups."""

    def __init__(self, path: Path = DBIP_FILE, sha256: str = DBIP_SHA256) -> None:
        data = gzip.decompress(path.read_bytes())
        if hashlib.sha256(data).hexdigest() != sha256:
            raise ValueError(f"{path.name} isn't the pinned DB-IP file (sha256 mismatch)")
        self.reader = maxminddb.open_database(io.BytesIO(data), maxminddb.MODE_FD)

    def __call__(self, ip: str) -> str | None:
        try:
            addr = ipaddress.ip_address(ip)
            if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
                addr = addr.ipv4_mapped
            record = self.reader.get(str(addr))
        except ValueError:
            return None
        country = record.get("country") if isinstance(record, dict) else None
        code = country.get("iso_code") if isinstance(country, dict) else None
        if isinstance(code, str) and COUNTRY_RE.match(code) and code not in NOT_COUNTRIES:
            return code
        return None


def load_countries(path: Path = DBIP_FILE) -> CountryLookup | None:
    """The lookup, or None if the file is missing or not the pinned one: smiles then get no flag."""
    try:
        return CountryLookup(path)
    except Exception as e:  # missing, altered, truncated, bad gzip: flags off, never a dead server
        print(f"smilebox: country lookup off: {e}")
        return None
