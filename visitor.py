from ipaddress import IPv6Address, ip_address
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, HttpUrl


class VisitContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page_url: HttpUrl | None = None
    referrer: HttpUrl | None = None


def redacted_url(value: HttpUrl | None) -> str | None:
    if value is None:
        return None
    parts = urlsplit(str(value))
    return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, "", ""))


def connection_info(request: Request) -> tuple[str, str, str | None]:
    if request.client is None:
        raise HTTPException(400, "Alamat koneksi pelanggan tidak tersedia")
    try:
        address = ip_address(request.client.host)
    except ValueError:
        raise HTTPException(400, "Alamat koneksi pelanggan tidak valid") from None
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    site_local = isinstance(address, IPv6Address) and address.is_site_local
    if address.is_loopback:
        scope = "loopback"
    elif address.is_global and not (address.is_multicast or address.is_reserved or site_local):
        scope = "public"
    else:
        scope = "non_public"
    user_agent = request.headers.get("user-agent")
    if user_agent is not None and len(user_agent) > 512:
        raise HTTPException(431, "User-Agent terlalu panjang (maksimal 512 karakter)")
    return str(address), scope, user_agent
