"""
cleanup_vouchers.py — Delete R2 voucher objects whose service date is more than 1 month in the past.

Object key format: vouchers/{uuid}_{YYYY-MM-DD}.html
Run daily via cron: 0 4 * * * /opt/momira-tc-tool/venv/bin/python /opt/momira-tc-tool/cleanup_vouchers.py
"""
import os
import re
from datetime import date
from dotenv import load_dotenv
from dateutil.relativedelta import relativedelta

load_dotenv()

DATE_RE = re.compile(r"_(\d{4}-\d{2}-\d{2})\.html$")
VOUCHER_PREFIX = "vouchers/"


def main():
    import boto3

    account_id = os.getenv("R2_ACCOUNT_ID", "")
    access_key = os.getenv("R2_ACCESS_KEY_ID", "")
    secret_key = os.getenv("R2_SECRET_ACCESS_KEY", "")
    bucket = os.getenv("R2_BUCKET_NAME", "")

    if not all([account_id, access_key, secret_key, bucket]):
        print("Missing R2 credentials — skipping cleanup.")
        return

    client = boto3.client(
        "s3",
        endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
    )

    today = date.today()
    deleted = 0
    skipped = 0

    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=VOUCHER_PREFIX):
        for obj in page.get("Contents") or []:
            key = obj["Key"]
            m = DATE_RE.search(key)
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
                client.delete_object(Bucket=bucket, Key=key)
                print(f"Deleted: {key} (service {svc_date}, expired {expiry})")
                deleted += 1

    print(f"Done — {deleted} deleted, {skipped} skipped (no date in key).")


if __name__ == "__main__":
    main()
