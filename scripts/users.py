"""Add, change and delete Fannotate users. Run it on the machine that hosts the servers; they can stay running.

uv run python scripts/users.py list
uv run python scripts/users.py add NAME [--budget USD]
uv run python scripts/users.py password NAME        set a new password, and log the user out everywhere
uv run python scripts/users.py rename NAME NEW_NAME
uv run python scripts/users.py budget NAME USD      monthly spending limit ("default": FANNOTATE_USER_MONTHLY_USD)
uv run python scripts/users.py disable NAME         block logging in, keeping everything
uv run python scripts/users.py enable NAME
uv run python scripts/users.py logout NAME          end all of the user's sessions
uv run python scripts/users.py delete NAME [--annotations]
uv run python scripts/users.py claim NAME           give the user the annotations made before there were users

Passwords are asked for, or generated with --generate, or read from standard input with --stdin.
"""

from __future__ import annotations

import argparse
import getpass
import json
import secrets
import shutil
import sys

from fannotate.config import settings
from fannotate.db import Database, User, today
from fannotate.security import MAX_PASSWORD, MIN_PASSWORD, hash_password


def read_password(args: argparse.Namespace) -> str:
    if args.generate:
        password = secrets.token_urlsafe(15)
        print(f"Password: {password}")
        return password
    if args.stdin:
        password = sys.stdin.readline().rstrip("\n")
    else:
        password = getpass.getpass("New password: ")
        if getpass.getpass("Again: ") != password:
            sys.exit("The passwords don't match.")
    if not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        sys.exit(f"A password needs {MIN_PASSWORD} to {MAX_PASSWORD} characters.")
    return password


def budget(value: str) -> float | None:
    if value == "default":
        return None
    usd = float(value)
    if not 0 <= usd < float("inf"):
        raise argparse.ArgumentTypeError("must be 0 or more")
    return usd


def job_files(owner: str):
    """(path, contents) of each job.json belonging to a user id ("" for jobs made before there were users)."""
    for path in sorted((settings.data_dir / "jobs").glob("*/job.json")):
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if job.get("owner", "") == owner:
            yield path, job


def show(db: Database) -> None:
    month = today()[:7]
    users = db.users()
    print(f"{'user':<24}{'status':<10}{'jobs':>5}{'spent ' + month:>16}{'limit':>10}")
    for u in users:
        limit = f"{settings.user_monthly_usd if u.monthly_usd is None else u.monthly_usd:.2f}"
        print(f"{u.username:<24}{'active' if u.enabled else 'disabled':<10}{sum(1 for _ in job_files(u.id)):>5}"
              f"{db.spent(month, u.id):>16.2f}{limit + ('*' if u.monthly_usd is None else ' '):>11}")
    print(f"\nEveryone: ${db.spent(month):.2f} of ${settings.total_monthly_usd:.2f} this month, "
          f"${db.spent(today()):.2f} of ${settings.total_daily_usd:.2f} today (UTC). * = default limit")
    if unowned := sum(1 for _ in job_files("")):
        print(f"{unowned} annotations have no owner and nobody can see them: `claim NAME` gives them to a user.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    commands.add_parser("list")
    p = {name: commands.add_parser(name) for name in
         ("add", "password", "rename", "budget", "disable", "enable", "logout", "delete", "claim")}
    for sub in p.values():
        sub.add_argument("name")
    for name in ("add", "password"):
        how = p[name].add_mutually_exclusive_group()
        how.add_argument("--generate", action="store_true", help="make up a password and print it")
        how.add_argument("--stdin", action="store_true", help="read the password from standard input")
    p["add"].add_argument("--budget", type=budget, default=None, metavar="USD")
    p["rename"].add_argument("new_name")
    p["budget"].add_argument("usd", type=budget, metavar="USD")
    p["delete"].add_argument("--annotations", action="store_true", help="also delete the user's annotations and uploads")
    p["delete"].add_argument("--yes", action="store_true", help="don't ask")
    args = parser.parse_args()

    db = Database(settings.data_dir)
    if args.command == "list":
        return show(db)
    if args.command == "add":
        if db.user_named(args.name):
            sys.exit(f"There is already a user named {args.name!r}.")
        db.add_user(args.name, hash_password(read_password(args)), args.budget)
        return print(f"Added {args.name}.")

    user: User | None = db.user_named(args.name)
    if user is None:
        sys.exit(f"There is no user named {args.name!r}.")
    if args.command == "password":
        db.set_password(user.id, hash_password(read_password(args)))
        print(f"Changed {user.username}'s password.")
    elif args.command == "rename":
        db.rename(user.id, args.new_name)
        print(f"Renamed {user.username} to {args.new_name}.")
    elif args.command == "budget":
        db.set_budget(user.id, args.usd)
        print(f"{user.username}'s limit is now {'the default' if args.usd is None else f'${args.usd:.2f}'} a month.")
    elif args.command in ("disable", "enable"):
        db.set_enabled(user.id, args.command == "enable")
        print(f"{user.username} is {args.command}d.")
    elif args.command == "logout":
        db.end_sessions(user.id)
        print(f"Logged {user.username} out everywhere.")
    elif args.command == "claim":
        claimed = 0
        for path, job in job_files(""):
            tmp = path.with_suffix(".claim")
            tmp.write_text(json.dumps({**job, "owner": user.id}, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
            claimed += 1
        print(f"{user.username} now owns {claimed} more annotations. Restart the job server to show them.")
    elif args.command == "delete":
        jobs = [path.parent for path, _ in job_files(user.id)]
        fate = "will be deleted too" if args.annotations else "will stay on disk, where nobody can open them"
        if not args.yes and input(f"Delete {user.username}? Their {len(jobs)} annotations {fate}. [y/N] ").lower() != "y":
            sys.exit("Nothing was deleted.")
        db.delete_user(user.id)
        if args.annotations:
            for folder in jobs:
                shutil.rmtree(folder)
        print(f"Deleted {user.username}.")


if __name__ == "__main__":
    try:
        main()
    except ValueError as e:
        sys.exit(str(e))
