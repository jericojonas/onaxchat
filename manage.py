import argparse
import base64
import binascii
import getpass
import json
import os
import sys
from pathlib import Path
from uuid import UUID

import httpx

from storage import Store
from database import DATABASE_ERRORS


def main():
    parser = argparse.ArgumentParser(description="Pengelolaan OnaxChat lokal")
    parser.add_argument("command", choices=[
        "create-agent", "reset-password", "configure-agent", "backup", "issue-machine-token", "revoke-machine-token",
        "import-roster", "set-ai-identity", "renew-employee-token", "sync-trusted-domains",
        "configure-knowledge-owner", "recover-knowledge-owner", "seed-knowledge-document"])
    parser.add_argument("--database", type=Path, default=Path(__file__).parent / "data" / "chat.sqlite3")
    parser.add_argument("--postgres-config", type=Path,
                        default=os.environ.get("CHAT_POSTGRES_CONFIG"),
                        help="Konfigurasi PostgreSQL privat; tanpa opsi/env ini tetap memakai SQLite")
    parser.add_argument("--output", type=Path, help="File baru untuk backup SQLite atau token JSON; tidak menimpa")
    parser.add_argument("--input", type=Path, help="Manifest roster privat JSON untuk import-roster")
    parser.add_argument("--name", help="Nama akun untuk configure-agent atau issue-machine-token")
    parser.add_argument("--role", choices=["agent", "admin", "bot"], default="agent")
    parser.add_argument("--group", action="append", default=[],
                        help="ID grup dari dashboard Pengaturan; ulangi untuk beberapa grup. Mengganti daftar saat configure-agent.")
    parser.add_argument("--limit", type=int, default=20, help="Kapasitas chat aktif (1-100)")
    parser.add_argument("--label", help="Label token mesin; tidak memberikan izin tulis")
    parser.add_argument("--ttl-hours", type=int, default=8, help="Masa berlaku token mesin, 1-24 jam")
    parser.add_argument("--token-id", type=UUID, help="ID token mesin yang akan dicabut, bukan rahasianya")
    parser.add_argument("--scope", action="append", choices=["messages:send", "chats:handoff", "presence:write", "employee:run"], default=[],
                        help="Izin tambahan token baru di luar chats:read; tidak mengubah token lama")
    parser.add_argument("--ai-identity", choices=["on", "off"],
                        help="Izinkan (on) atau cabut (off) kemampuan akun non-bot (mis. admin) menerbitkan token mesin")
    parser.add_argument("--dry-run", action="store_true", help="Pratinjau sync-trusted-domains tanpa menyimpan")
    parser.add_argument("--knowledge-family", choices=["workspace_b", "workspace_a"],
                        help="Keluarga Knowledge Base untuk konfigurasi owner awal")
    parser.add_argument("--knowledge-sha256", help="SHA-256 sumber LiveChat yang telah diverifikasi")
    args = parser.parse_args()
    if args.command == "sync-trusted-domains":
        from trusted_domains import fetch_domains, synchronize

        if args.postgres_config is None and not args.database.is_file():
            parser.error("sync-trusted-domains memerlukan database instance yang sudah ada")
        try:
            origins = fetch_domains()
            result = synchronize(Store(args.database, postgres_config=args.postgres_config),
                                 origins, dry_run=args.dry_run)
        except (httpx.HTTPError, ValueError, OSError, *DATABASE_ERRORS) as exc:
            raise SystemExit(f"Sinkronisasi Trusted domains gagal: {exc}") from exc
        print(json.dumps(result))
        return
    seed_document = args.command == "seed-knowledge-document"
    knowledge_enabled = os.environ.get("CHAT_KNOWLEDGE_ENABLED") == "1" or seed_document
    store = Store(args.database, postgres_config=args.postgres_config, knowledge_enabled=knowledge_enabled,
                  knowledge_document_enabled=seed_document)
    if args.command == "import-roster":
        if args.input is None:
            parser.error("import-roster memerlukan --input")
        try:
            if args.input.stat().st_size > 75 * 1024 * 1024:
                raise ValueError("Manifest terlalu besar.")
            entries = json.loads(args.input.read_text(encoding="utf-8"))
            if not isinstance(entries, list) or not 1 <= len(entries) <= 100:
                raise ValueError("Manifest harus berupa daftar 1-100 agen.")
            for entry in entries:
                if not isinstance(entry, dict) or set(entry) - {"source_id", "name", "groups", "photo", "existing_id"}:
                    raise ValueError("Kolom manifest tidak valid.")
                entry["photo"] = base64.b64decode(entry["photo"], validate=True)
            store.import_roster(entries)
        except (ValueError, KeyError, TypeError, binascii.Error, OSError) as exc:
            raise SystemExit(f"Impor roster gagal: {exc}") from exc
        print(f"Impor {len(entries)} agen selesai; akun baru tidak menerima chat dan memerlukan reset password.")
    elif args.command == "create-agent":
        name = input("Nama agen: ").strip()
        password = getpass.getpass("Password akun dashboard cadangan: ")
        if password != getpass.getpass("Ulangi password: "):
            raise SystemExit("Password tidak sama; akun tidak dibuat.")
        try:
            store.create_agent(name, password, role=args.role, groups=args.group, chat_limit=args.limit)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        print("Akun agen dibuat.")
    elif args.command == "reset-password":
        names = store.login_account_names()
        match = next((name for name in names if args.name and name.lower() == args.name.lower()), None)
        if match is None:
            raise SystemExit("Isi --name dengan salah satu akun: " + (", ".join(names) or "(belum ada akun)"))
        password = getpass.getpass(f"Password baru untuk {match}: ")
        if password != getpass.getpass("Ulangi password: "):
            raise SystemExit("Password tidak sama; akun tidak diubah.")
        try:
            suspended = store.recover_agent_password(match, password)
        except (ValueError, LookupError, PermissionError) as exc:
            raise SystemExit(str(exc)) from exc
        print("Password diperbarui; semua sesi akun ini dikeluarkan.")
        if suspended:
            print("Perhatian: akun ini sedang di-suspend sehingga belum bisa login.")
    elif args.command == "configure-agent":
        if not args.name:
            parser.error("configure-agent memerlukan --name")
        try:
            store.configure_agent(args.name, role=args.role, groups=args.group, chat_limit=args.limit)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        print("Kebijakan akun diperbarui; sesi dan token mesin dicabut, penerimaan chat dimatikan. Login ulang diperlukan.")
    elif args.command == "backup":
        if args.output is None:
            parser.error("backup memerlukan --output")
        print(f"Backup terverifikasi: {store.backup(args.output)}")
    elif args.command == "issue-machine-token":
        if not args.name or not args.label or args.output is None:
            parser.error("issue-machine-token memerlukan --name, --label, --group, dan --output")
        try:
            grant = store.issue_machine_token(args.name, groups=args.group, label=args.label,
                                             ttl_hours=args.ttl_hours, scopes=["chats:read", *args.scope])
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        try:
            with open(args.output, "x", encoding="utf-8",
                      opener=lambda name, flags: os.open(name, flags, 0o600)) as output:
                json.dump(grant, output, ensure_ascii=False, indent=2)
                output.write("\n")
        except OSError as exc:
            store.revoke_machine_token(grant["id"])
            raise SystemExit(f"File token gagal dibuat; token baru sudah dicabut: {exc}") from exc
        print(f"Token mesin {grant['id']} disimpan privat di {args.output}; scope={','.join(grant['scopes'])}.")
    elif args.command == "set-ai-identity":
        if not args.name or args.ai_identity not in ("on", "off"):
            parser.error("set-ai-identity memerlukan --name dan --ai-identity on/off")
        try:
            store.set_ai_identity(args.name, args.ai_identity == "on")
        except LookupError as exc:
            raise SystemExit(str(exc)) from exc
        print(f"Identitas AI untuk {args.name} di-set {args.ai_identity}; token mesin lama dicabut jika off.")
    elif args.command == "renew-employee-token":
        if args.input is None or not args.name or not args.group:
            parser.error("renew-employee-token memerlukan --input, --name dan --group")
        credential = (json.load(sys.stdin) if str(args.input) == "-"
                      else json.loads(args.input.read_text()))
        try:
            expires = store.renew_employee_token(credential["token"], name=args.name, groups=args.group)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        print(json.dumps({"expires_at": expires}))
    elif args.command == "revoke-machine-token":
        if args.token_id is None:
            parser.error("revoke-machine-token memerlukan --token-id")
        try:
            store.revoke_machine_token(str(args.token_id))
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        print("Token mesin dicabut; sesi dashboard tidak diubah.")
    elif args.command == "configure-knowledge-owner":
        if not args.knowledge_family:
            parser.error("configure-knowledge-owner memerlukan --knowledge-family")
        try:
            store.configure_knowledge_owner(args.knowledge_family)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        print("Owner Knowledge Base dikonfigurasi.")
    elif args.command == "seed-knowledge-document":
        if not args.input or not args.knowledge_family or not args.knowledge_sha256:
            parser.error("seed-knowledge-document memerlukan --input, --knowledge-family dan --knowledge-sha256")
        import knowledge_base
        try:
            if not args.input.is_absolute():
                raise ValueError("Sumber KB harus berupa path absolut.")
            source = knowledge_base.load_source(args.input, args.knowledge_family, args.knowledge_family)
            if source["sha256"] != args.knowledge_sha256:
                raise ValueError("Hash sumber tidak sama dengan sumber LiveChat yang diverifikasi.")
            knowledge_base.seed_document(store, args.knowledge_family, source["content"])
        except ValueError as exc:
            raise SystemExit(f"Inisialisasi dokumen KB gagal: {exc}") from exc
        print(f"Dokumen KB {args.knowledge_family} diinisialisasi pada revisi 0.")
    elif args.command == "recover-knowledge-owner":
        password = getpass.getpass("Password baru owner Knowledge Base: ")
        if password != getpass.getpass("Ulangi password: "):
            raise SystemExit("Password tidak sama; akun tidak diubah.")
        try:
            store.recover_knowledge_owner_password(password)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        print("Password owner diperbarui dan sesi dashboard dicabut; worker AI tidak diubah.")


if __name__ == "__main__":
    main()
