"""Sign an alert and POST it to the webhook. --count sends a concurrent alert storm.

The secret is read from TRIAGE_WEBHOOK_SECRET. No model calls are made by this script, but a
running worker investigates the incident it creates."""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

from api_server.security import SIGNATURE_HEADER, TIMESTAMP_HEADER, sign
from triage_domain import AlertEvent

DEFAULT_URL = "http://127.0.0.1:8000/webhooks/alerts"


def storm(alert: AlertEvent, count: int) -> list[AlertEvent]:
    """One alert unchanged (so resending it is a redelivery); more get fresh distinct IDs."""
    if count == 1:
        return [alert]
    run = uuid.uuid4().hex[:8]
    return [
        alert.model_copy(update={"alert_id": f"{alert.alert_id[:100]}-{run}-{index}"})
        for index in range(count)
    ]


def post(url: str, secret: str, alert: AlertEvent) -> tuple[int, str]:
    """(status, response text). Status 0 means the request never got a response."""
    body = alert.model_dump_json().encode()
    timestamp = str(int(time.time()))
    request = urllib.request.Request(  # noqa: S310 - scheme checked in main
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            TIMESTAMP_HEADER: timestamp,
            SIGNATURE_HEADER: sign(secret, timestamp, body),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()
    except OSError as error:
        return 0, str(error)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL, help="full webhook URL")
    parser.add_argument("--alert-file", type=Path, required=True, help="AlertEvent JSON")
    parser.add_argument("--count", type=int, default=1, help="alerts to send concurrently")
    args = parser.parse_args()
    secret = os.environ.get("TRIAGE_WEBHOOK_SECRET", "")
    if not secret:
        parser.error("TRIAGE_WEBHOOK_SECRET must be set")
    if urlsplit(args.url).scheme not in ("http", "https"):
        parser.error("--url must be http or https")
    if args.count < 1:
        parser.error("--count must be at least 1")

    alerts = storm(AlertEvent.model_validate_json(args.alert_file.read_bytes()), args.count)
    with ThreadPoolExecutor(max_workers=min(len(alerts), 50)) as pool:
        results = list(pool.map(lambda alert: post(args.url, secret, alert), alerts))

    for status, text in results[:1] if args.count > 1 else results:
        print(status, text)
    if args.count > 1:
        accepted = [json.loads(text) for status, text in results if status == 202]
        print(f"statuses: {dict(Counter(status for status, _ in results))}")
        print(f"distinct incidents: {len({a['incident_id'] for a in accepted})}")
        print(f"distinct workflows: {len({a['workflow_id'] for a in accepted})}")
    return 0 if all(status == 202 for status, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
