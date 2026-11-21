"""Server commands for Akun. The password is typed at the prompt, never passed
as an argument or read from a file, so it stays out of shell history and the repo.

    python -m app.modules.accounts.cli create-member --name "Nama" --email a@b.test
    python -m app.modules.accounts.cli create-admin --name "Nama" --username admin
    python -m app.modules.accounts.cli deactivate nama@contoh.test
    python -m app.modules.accounts.cli activate nama@contoh.test
    python -m app.modules.accounts.cli set-password nama@contoh.test
    python -m app.modules.accounts.cli list

In Docker: `docker compose exec app python -m app.modules.accounts.cli ...`.
"""

import argparse
import getpass
import sys
from collections.abc import Callable, Sequence

from app.core.config import Settings
from app.core.database import Database

from .application.models import AccountAdminError
from .application.service import AccountService

PasswordReader = Callable[[str], str]


class PromptUnavailable(AccountAdminError):
    pass


def read_typed_password(prompt: str) -> str:
    if not sys.stdin.isatty():
        raise PromptUnavailable(
            "Password harus diketik di terminal; jalankan perintah ini"
            " secara interaktif (docker compose exec, bukan exec -T)."
        )
    return getpass.getpass(prompt)


def _new_password(read: PasswordReader) -> str:
    first = read("Password baru: ")
    if read("Ulangi password: ") != first:
        raise AccountAdminError("Kedua password tidak sama.")
    return first


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.modules.accounts.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    member = commands.add_parser("create-member", help="buat Akun anggota")
    member.add_argument("--name", required=True)
    member.add_argument("--email", required=True)
    admin = commands.add_parser("create-admin", help="buat Akun Admin PRISM")
    admin.add_argument("--name", required=True)
    admin.add_argument("--username", required=True)
    for name, text in (
        ("deactivate", "nonaktifkan Akun dan akhiri sesinya"),
        ("activate", "aktifkan kembali Akun"),
        ("set-password", "tetapkan ulang password dan akhiri sesinya"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("identifier", help="email atau username")
    commands.add_parser("list", help="daftar Akun")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    read_password: PasswordReader = read_typed_password,
    database: Database | None = None,
    accounts: AccountService | None = None,
    out=None,
) -> int:
    out = out or sys.stdout
    args = _parser().parse_args(argv)
    owned = database is None
    database = database or Database(Settings())
    accounts = accounts or AccountService()
    try:
        if args.command in ("create-member", "create-admin"):
            password = _new_password(read_password)
            member = args.command == "create-member"
            with database.transaction() as db:
                account = accounts.create(
                    db,
                    name=args.name,
                    role="MEMBER" if member else "ADMIN",
                    identity=args.email if member else args.username,
                    password=password,
                )
            print(f"Akun dibuat: {account.email or account.username}", file=out)
        elif args.command in ("deactivate", "activate"):
            active = args.command == "activate"
            with database.transaction() as db:
                account = accounts.set_active(db, args.identifier, active)
            state = "aktif" if active else "nonaktif; sesinya berakhir"
            print(f"{account.email or account.username}: {state}", file=out)
        elif args.command == "set-password":
            with database.transaction() as db:
                accounts.get(db, args.identifier)  # before asking for a password
            password = _new_password(read_password)
            with database.transaction() as db:
                account = accounts.set_password(db, args.identifier, password)
            who = account.email or account.username
            print(f"Password {who} diganti; sesinya berakhir", file=out)
        else:
            with database.transaction() as db:
                for account, active in accounts.list(db):
                    print(
                        f"{account.role:6} {'aktif' if active else 'nonaktif':8} "
                        f"{account.email or account.username}  {account.name}",
                        file=out,
                    )
    except AccountAdminError as error:
        print(f"Gagal: {error}", file=sys.stderr)
        return 1
    finally:
        if owned:
            database.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
