import json
import re
import threading
from datetime import datetime, timezone
from ipaddress import ip_address, ip_network
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


ACCESS_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS access_restrictions ("
    "id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL, "
    "ips TEXT NOT NULL, revision INTEGER NOT NULL, pending TEXT, "
    "updated_at TEXT, updated_by TEXT)"
)


class AccessConflict(Exception):
    pass


class CloudflareError(Exception):
    pass


def agent_path(path):
    return any(path == prefix or path.startswith(prefix + "/")
               for prefix in ("/agent", "/api/agent", "/api/admin"))


def normalize_ips(values):
    result = []
    for value in values:
        value = value.strip()
        if "*" in value:
            parts = value.split(".")
            first = next((i for i, part in enumerate(parts) if part == "*"), -1)
            if (len(parts) != 4 or first < 1
                    or any(part != "*" for part in parts[first:])):
                raise ValueError("Wildcard IPv4 hanya boleh di bagian akhir, misalnya 112.134.*.*.")
            value = ".".join(parts[:first] + ["0"] * (4 - first)) + f"/{first * 8}"
        try:
            network = ip_network(value, strict=False)
        except ValueError:
            raise ValueError("Daftar berisi IP atau CIDR yang tidak valid.") from None
        if (network.prefixlen == 0 or not network.network_address.is_global
                or not network.broadcast_address.is_global):
            raise ValueError("Gunakan IP publik atau CIDR publik; seluruh internet tidak boleh diizinkan.")
        text = str(network)
        if text not in result:
            result.append(text)
    if len(result) > 100:
        raise ValueError("Maksimal 100 alamat atau rentang IP.")
    return result


def contains(policy, address):
    return not policy["enabled"] or any(
        address in ip_network(value) for value in policy["ips"])


def expression(host, policy, monitor_ip=None):
    path = "http.request.uri.path"
    machine = f'({path} eq "/api/machine" or starts_with({path}, "/api/machine/"))'
    agents = " or ".join(
        f'{path} eq "{prefix}" or starts_with({path}, "{prefix}/")'
        for prefix in ("/agent", "/api/agent", "/api/admin"))
    clauses = [machine]
    if policy["enabled"]:
        clauses.append(f'(({agents}) and not ip.src in {{{" ".join(policy["ips"])}}})')
    health = f'(http.request.method eq "GET" and {path} eq "/_monitor/health")'
    if monitor_ip:
        valid = f'(ip.src eq {ip_address(monitor_ip)} and {health})'
        clauses.extend([
            f'({path} eq "/_monitor/health" and not {valid})',
            f'(ip.src eq {ip_address(monitor_ip)} and not {health})',
        ])
    else:
        clauses.append(f'{path} eq "/_monitor/health"')
    value = f'(http.host eq "{host}" and ({" or ".join(clauses)}))'
    if len(value) > 4096:
        raise ValueError("Daftar IP terlalu panjang untuk rule Cloudflare. Kurangi rentang atau alamat.")
    return value


class Cloudflare:
    def __init__(self, token, zone_id, ruleset_id, rule_id):
        if not token or not all(re.fullmatch(r"[a-f0-9]{32}", value or "")
                                for value in (zone_id, ruleset_id, rule_id)):
            raise ValueError("Konfigurasi sinkronisasi Cloudflare belum lengkap.")
        self.token = token
        self.url = (f"https://api.cloudflare.com/client/v4/zones/{zone_id}"
                    f"/rulesets/{ruleset_id}")
        self.rule_id = rule_id

    def request(self, method, suffix="", body=None):
        request = Request(self.url + suffix, method=method,
                          data=json.dumps(body).encode() if body is not None else None,
                          headers={"Authorization": "Bearer " + self.token,
                                   "Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=10) as response:
                data = json.load(response)
        except HTTPError as error:
            raise CloudflareError(f"Cloudflare HTTP {error.code}. Periksa izin dan masa berlaku token.") from None
        except (URLError, TimeoutError, OSError):
            raise CloudflareError("Cloudflare tidak dapat dihubungi. Coba Simpan lagi.") from None
        except (ValueError, UnicodeError):
            raise CloudflareError("Respons Cloudflare tidak valid.") from None
        if not isinstance(data, dict) or data.get("success") is not True:
            raise CloudflareError("Cloudflare menolak sinkronisasi.")
        return data.get("result")

    def rule(self):
        result = self.request("GET")
        if (not isinstance(result, dict) or not isinstance(result.get("rules"), list)
                or not all(isinstance(item, dict) for item in result["rules"])):
            raise CloudflareError("Daftar rule Cloudflare tidak valid.")
        rules = [item for item in result["rules"] if item.get("id") == self.rule_id]
        if len(rules) != 1 or rules[0].get("action") != "block" or not rules[0].get("enabled", True):
            raise CloudflareError("Rule staging tidak ditemukan, berubah aksi, atau dinonaktifkan.")
        return rules[0]

    def synchronize(self, previous, target):
        rule = self.rule()
        if rule.get("expression") not in {previous, target}:
            raise AccessConflict("Rule Cloudflare diubah di luar aplikasi. Periksa rule staging sebelum melanjutkan.")
        if rule["expression"] != target:
            body = {key: rule[key] for key in ("description", "ref", "logging")
                    if key in rule}
            body.update(action="block", enabled=True, expression=target)
            self.request("PATCH", "/rules/" + self.rule_id, body)
        if self.rule().get("expression") != target:
            raise CloudflareError("Cloudflare belum mengonfirmasi rule baru. Coba Simpan lagi.")


class AccessRestrictions:
    def __init__(self, store, initial_ips, cloudflare, host, monitor_ip=None):
        self.store, self.cloudflare = store, cloudflare
        self.host, self.monitor_ip = host, monitor_ip
        self.lock = threading.Lock()
        ips = normalize_ips(initial_ips)
        if not ips:
            raise ValueError("Whitelist awal tidak boleh kosong.")
        with store.connect() as db:
            if store.postgres_config is None:
                db.execute(ACCESS_SCHEMA)
            db.execute("INSERT INTO access_restrictions(id,enabled,ips,revision) "
                       "VALUES (1,1,?,0) ON CONFLICT DO NOTHING", (json.dumps(ips),))

    def policy(self):
        with self.store.connect() as db:
            row = dict(db.execute("SELECT * FROM access_restrictions WHERE id=1").fetchone())
        row["enabled"] = bool(row["enabled"])
        row["ips"] = json.loads(row["ips"])
        row["pending"] = json.loads(row["pending"]) if row["pending"] else None
        return row

    def allows(self, address):
        policy = self.policy()
        return contains(policy, address) and (
            not policy["pending"] or contains(policy["pending"], address))

    def view(self, current_ip):
        policy = self.policy()
        draft = policy["pending"] or policy
        return {"configured": True, "enabled": draft["enabled"], "ips": draft["ips"],
                "revision": policy["revision"], "pending": bool(policy["pending"]),
                "updated_at": policy["updated_at"], "current_ip": current_ip}

    def save(self, enabled, ips, revision, current_ip, actor):
        ips = normalize_ips(ips)
        target = {"enabled": enabled, "ips": ips}
        if enabled and not ips:
            raise ValueError("Isi minimal satu IP ketika pembatasan diaktifkan.")
        if not contains(target, ip_address(current_ip)):
            raise ValueError("IP Anda saat ini harus tetap diizinkan agar akses tidak terkunci.")
        wanted = expression(self.host, target, self.monitor_ip)
        if not self.lock.acquire(blocking=False):
            raise AccessConflict("Sinkronisasi sedang berjalan. Tunggu lalu coba lagi.")
        try:
            policy = self.policy()
            if policy["revision"] != revision:
                raise AccessConflict("Pengaturan telah berubah. Buka kembali Settings sebelum menyimpan.")
            if policy["pending"] and any(policy["pending"][key] != target[key] for key in target):
                raise AccessConflict("Selesaikan sinkronisasi tertunda sebelum membuat perubahan lain.")
            pending = policy["pending"] or {
                **target, "actor": actor,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            with self.store.connect() as db:
                db.execute("UPDATE access_restrictions SET pending=? WHERE id=1",
                           (json.dumps(pending),))
            # Pending policy is an intersection: an interrupted update cannot open access.
            self.cloudflare.synchronize(
                expression(self.host, policy, self.monitor_ip), wanted)
            with self.store.connect() as db:
                db.execute("UPDATE access_restrictions SET enabled=?,ips=?,revision=revision+1,"
                           "pending=NULL,updated_at=?,updated_by=? WHERE id=1",
                           (enabled, json.dumps(ips), pending["timestamp"], pending["actor"]))
        finally:
            self.lock.release()
        return self.view(current_ip)
