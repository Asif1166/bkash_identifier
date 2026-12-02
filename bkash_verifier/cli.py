"""
Admin helpers.
  python -m bkash_verifier.cli gen-secret            # make an API client secret
  python -m bkash_verifier.cli show DL168G80YK        # inspect a transaction
  python -m bkash_verifier.cli release DL168G80YK     # undo a claim (e.g. order cancelled)
  python -m bkash_verifier.cli status                 # monitor health + counts
  python -m bkash_verifier.cli attempts [-n 20]       # recent verify attempts
"""

from __future__ import annotations

import argparse
import secrets

from sqlalchemy import func, select

from .config import get_settings
from .db import SyncState, Transaction, VerifyAttempt, init_db, session_scope
from .parsing import normalize_trx_id


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("gen-secret")
    sub.add_parser("show").add_argument("trx")
    r = sub.add_parser("release")
    r.add_argument("trx")
    r.add_argument("--yes", action="store_true")
    sub.add_parser("status")
    a = sub.add_parser("attempts")
    a.add_argument("-n", type=int, default=20)
    args = p.parse_args()

    if args.cmd == "gen-secret":
        print(secrets.token_urlsafe(48))
        return

    init_db(get_settings().database_url)
    with session_scope() as db:
        if args.cmd == "show":
            t = db.get(Transaction, normalize_trx_id(args.trx))
            if not t:
                print("not found")
                return
            for k in ("trx_id", "txn_time", "from_wallet", "to_wallet", "txn_type", "channel", "amount_paisa",
                      "flow", "status", "first_seen_at", "claimed_client_id", "claimed_order_id", "claimed_at"):
                print(f"{k:18} {getattr(t, k)}")
        elif args.cmd == "release":
            t = db.get(Transaction, normalize_trx_id(args.trx))
            if not t or not t.claimed_order_id:
                print("not found or not claimed")
                return
            if not args.yes and input(f"Release {t.trx_id} from order {t.claimed_order_id}? [y/N] ").lower() != "y":
                return
            t.claimed_order_id = t.claimed_client_id = t.claimed_at = None
            print("released")
        elif args.cmd == "status":
            st = db.get(SyncState, 1)
            print("monitor:", st.status if st else "never_run", "| last ok:", st.last_success_at if st else None)
            if st and st.last_error:
                print("last error:", st.last_error[:300])
            print("transactions:", db.scalar(select(func.count()).select_from(Transaction)),
                  "| claimed:", db.scalar(select(func.count()).select_from(Transaction)
                                         .where(Transaction.claimed_order_id.is_not(None))))
        elif args.cmd == "attempts":
            for v in db.scalars(select(VerifyAttempt).order_by(VerifyAttempt.id.desc()).limit(args.n)):
                print(v.created_at, v.client_id, v.ip, v.trx_id, v.order_id, v.phone_hint, v.result, v.reason)


if __name__ == "__main__":
    main()
