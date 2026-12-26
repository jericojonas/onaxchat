import re
from decimal import Decimal, InvalidOperation
from ipaddress import ip_address
from urllib.parse import urlsplit


def form_fields(fields):
    if not isinstance(fields, list) or len(fields) > 20:
        raise ValueError("Maksimal 20 pertanyaan tambahan.")
    result, ids = [], {"login_id", "category", "group_id", "name"}
    for field in fields:
        if not isinstance(field, dict) or set(field) - {"id", "label", "type", "required", "options"}:
            raise ValueError("Format pertanyaan tidak valid.")
        key, label, kind = field.get("id"), field.get("label"), field.get("type")
        if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", key) or key in ids:
            raise ValueError("ID pertanyaan harus unik, 1-40 huruf kecil/angka/_, bukan ID field bawaan.")
        if not isinstance(label, str) or not 1 <= len(label.strip()) <= 120:
            raise ValueError("Label pertanyaan wajib diisi, maksimal 120 karakter.")
        if not isinstance(kind, str) or kind not in {"text", "textarea", "email", "number", "select", "checkbox"}:
            raise ValueError("Jenis pertanyaan tidak didukung.")
        required, options = field.get("required", False), field.get("options", [])
        if not isinstance(required, bool) or not isinstance(options, list) or len(options) > 30:
            raise ValueError("Pengaturan pertanyaan tidak valid.")
        if any(not isinstance(value, str) or not 1 <= len(value.strip()) <= 120 for value in options):
            raise ValueError("Pilihan jawaban wajib berupa teks 1-120 karakter.")
        options = [value.strip() for value in options]
        if len(set(options)) != len(options) or (kind == "select" and not options) or (kind != "select" and options):
            raise ValueError("Pilihan harus unik dan hanya digunakan pada dropdown.")
        result.append({"id": key, "label": label.strip(), "type": kind, "required": required, "options": options})
        ids.add(key)
    return result


def form_answers(fields, answers):
    if not isinstance(answers, dict) or set(answers) - {field["id"] for field in fields}:
        raise ValueError("Jawaban tidak sesuai pertanyaan pada widget.")
    result = []
    for field in fields:
        value = answers.get(field["id"], False if field["type"] == "checkbox" else "")
        if field["type"] == "checkbox":
            if not isinstance(value, bool) or (field["required"] and not value):
                raise ValueError(f"{field['label']} harus dicentang.")
            answer = "Ya" if value else "Tidak"
        else:
            if not isinstance(value, str) or len(value) > 1000:
                raise ValueError(f"{field['label']} harus berupa teks maksimal 1000 karakter.")
            answer = value.strip()
            if field["required"] and not answer:
                raise ValueError(f"{field['label']} wajib diisi.")
            if answer and field["type"] == "select" and answer not in field["options"]:
                raise ValueError(f"Pilihan {field['label']} tidak tersedia.")
            if answer and field["type"] == "email" and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", answer):
                raise ValueError(f"Alamat email {field['label']} tidak valid.")
            if answer and field["type"] == "number":
                try:
                    valid = Decimal(answer).is_finite()
                except InvalidOperation:
                    valid = False
                if not valid:
                    raise ValueError(f"{field['label']} harus berupa angka.")
        result.append({"id": field["id"], "label": field["label"], "answer": answer})
    return result


def embed_origins(origins):
    if not isinstance(origins, list) or len(origins) > 30:
        raise ValueError("Maksimal 30 origin website.")
    result = []
    for origin in origins:
        if not isinstance(origin, str):
            raise ValueError("Origin website tidak valid.")
        parts = urlsplit(origin)
        if (not parts.hostname or parts.username or parts.password or parts.query or parts.fragment
                or parts.path not in {"", "/"} or parts.scheme not in {"http", "https"}
                or (parts.scheme == "http" and parts.hostname not in {"localhost", "127.0.0.1", "::1"})
                or "*" in origin or any(character.isspace() for character in origin)):
            raise ValueError("Gunakan origin HTTPS tanpa path/kredensial/wildcard (HTTP hanya untuk localhost).")
        try:
            port = parts.port
            hostname = parts.hostname.encode("idna").decode("ascii").lower()
            if ":" in hostname:
                ip_address(hostname)
                hostname = f"[{hostname}]"
            elif (len(hostname) > 253 or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                                           for label in hostname.split("."))):
                raise ValueError("Hostname tidak valid")
        except ValueError as error:
            raise ValueError("Hostname atau port origin website tidak valid.") from error
        suffix = f":{port}" if port is not None and port != (443 if parts.scheme == "https" else 80) else ""
        value = f"{parts.scheme}://{hostname}{suffix}"
        if value not in result:
            result.append(value)
    return result
