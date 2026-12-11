"""
cleanup_vouchers.py — Delete voucher files whose service date is more than 1 month in the past.

Filename format: {uuid}_{YYYY-MM-DD}.html
Run daily via cron: 0 4 * * * /opt/momira-tc-tool/venv/bin/python /opt/momira-tc-tool/cleanup_vouchers.py
"""
import os
import re
from datetime import date
from dateutil.relativedelta import relativedelta

VOUCHER_DIR = "/opt/momira-tc-tool/vouchers"
DATE_RE = re.compile(r"_(\d{4}-\d{2}-\d{2})\.html$")


def main():
    if not os.path.isdir(VOUCHER_DIR):
        print(f"Voucher directory not found: {VOUCHER_DIR}")
        return
    today = date.today()
    deleted = 0
    skipped = 0
    for fname in os.listdir(VOUCHER_DIR):
        m = DATE_RE.search(fname)
        if not m:
            skipped += 1
            continue
        try:
            svc_date = date.fromisoformat(m.group(1))
        except ValueError:
            skipped += 1
            continue
        expiry = svc_date + relativedelta(months=1)
        if today > expiry:
            os.remove(os.path.join(VOUCHER_DIR, fname))
            print(f"Deleted: {fname} (service {svc_date}, expired {expiry})")
            deleted += 1
    print(f"Done — {deleted} deleted, {skipped} skipped.")


if __name__ == "__main__":
    main()
