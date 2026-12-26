import http.client
import json
import os
import re
from pathlib import Path


PAIRING_CODE = re.compile(r"[A-Za-z0-9_-]{43}")


def load_issuer_key() -> str | None:
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if not directory:
        return None
    try:
        key = (Path(directory) / "office-panel-issuer").read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return None
    if not PAIRING_CODE.fullmatch(key):
        raise ValueError("Format kredensial penerbit Workspace A tidak valid")
    return key


def issue_browser_code(key: str) -> str:
    connection = http.client.HTTPConnection("127.0.0.1", 8813, timeout=4)
    try:
        connection.request("POST", "/api/office/pairing", b'{"mode":"browser"}',
                           {"Content-Type": "application/json", "X-API-Key": key})
        with connection.getresponse() as response:
            if response.status != 200:
                raise ValueError("Koordinator menolak penerbitan kode")
            raw = response.read(257)
        if len(raw) > 256:
            raise ValueError("Respons koordinator terlalu besar")
        data = json.loads(raw)
        code = data.get("code") if isinstance(data, dict) else None
        if not isinstance(code, str) or not PAIRING_CODE.fullmatch(code):
            raise ValueError("Respons koordinator tidak valid")
        return code
    finally:
        connection.close()
