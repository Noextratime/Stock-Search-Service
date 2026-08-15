#!/usr/bin/env python3
"""Send one email via AWS SES (boto3).

Body comes from --body or, if omitted, stdin. Configuration via env:
  SES_FROM_EMAIL    verified SES sender (e.g. noreply@example.com)   [required]
  EMAIL_RECIPIENTS  comma-separated recipients (default, no --to)    [required unless --to given]
  AWS_REGION / AWS_DEFAULT_REGION   SES region (default ap-northeast-2)
AWS credentials come from the standard env vars / default chain
(AWS_ACCESS_KEY_ID + AWS_SECRET_ACCESS_KEY of the hermes-bedrock user).

--to (optional): comma-separated recipient override for callers that need a
per-invocation dynamic recipient (webui signup/password-reset emails going to
whichever real user email, as opposed to the fixed ops-inbox alert path that
healthcheck.sh uses). When --to is omitted, behavior is byte-for-byte identical
to before this flag existed — healthcheck.sh's send_alert() never passes it, so
its existing EMAIL_RECIPIENTS-based calls are completely unaffected.

Exit codes: 0 ok / nothing to send, 1 SES error, 2 misconfiguration.
Designed to be testable on its own (small body) before wiring the full pipeline.
"""
import argparse
import os
import sys

import boto3
from botocore.exceptions import BotoCoreError, ClientError


def main() -> int:
    ap = argparse.ArgumentParser(description="Send an email via AWS SES.")
    ap.add_argument("--subject", required=True)
    ap.add_argument("--body", help="Body text; if omitted, read from stdin.")
    ap.add_argument("--to", help="Comma-separated recipient override; default is EMAIL_RECIPIENTS env.")
    args = ap.parse_args()

    body = args.body if args.body is not None else sys.stdin.read()
    sender = os.environ.get("SES_FROM_EMAIL", "").strip()
    if args.to:
        recips = [r.strip() for r in args.to.split(",") if r.strip()]
    else:
        recips = [r.strip() for r in os.environ.get("EMAIL_RECIPIENTS", "").split(",") if r.strip()]
    region = (os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "ap-northeast-2").strip()

    if not sender or not recips:
        sys.stderr.write("[ERROR] SES_FROM_EMAIL and EMAIL_RECIPIENTS env vars are required\n")
        return 2
    if not body.strip():
        sys.stderr.write("[WARN] empty body; nothing sent\n")
        return 0

    ses = boto3.client("ses", region_name=region)
    try:
        resp = ses.send_email(
            Source=sender,
            Destination={"ToAddresses": recips},
            Message={
                "Subject": {"Data": args.subject, "Charset": "UTF-8"},
                "Body": {"Text": {"Data": body, "Charset": "UTF-8"}},
            },
        )
    except (ClientError, BotoCoreError) as e:
        sys.stderr.write(f"[WARN] email send failed: {e}\n")
        return 1

    print(f"[OK] email sent: {len(recips)} recipient(s) (MessageId={resp['MessageId']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
