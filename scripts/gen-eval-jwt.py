#!/usr/bin/env python3
"""Mint a short-lived internal JWT for the local retrieval eval harness (`make eval`).

The token is signed with the api-gateway internal private key of YOUR local
dev stack (see scripts/generate-internal-keypair.sh). Nothing is committed:
the token is printed to stdout so it can be exported for one session.

Usage:
    export API_GATEWAY_INTERNAL_JWT_PRIVATE_KEY="$(cat /path/to/dev-private-key.pem)"
    export EVAL_INTERNAL_JWT="$(python scripts/gen-eval-jwt.py)"
    make eval
"""

from __future__ import annotations

import argparse
import os
import sys
import time

import jwt  # PyJWT[crypto], already a dependency of the services


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--private-key-file", help="PEM file (default: $API_GATEWAY_INTERNAL_JWT_PRIVATE_KEY)")
    parser.add_argument("--ttl-hours", type=float, default=12.0, help="token lifetime in hours (default 12)")
    parser.add_argument("--sub", default="00000000-0000-0000-0000-000000000099")
    parser.add_argument("--tenant-id", default="00000000-0000-0000-0000-000000000001")
    args = parser.parse_args()

    if args.private_key_file:
        with open(args.private_key_file, encoding="utf-8") as fh:
            key = fh.read()
    else:
        key = os.environ.get("API_GATEWAY_INTERNAL_JWT_PRIVATE_KEY", "").replace("\\n", "\n")
    if not key.strip():
        print("error: pass --private-key-file or set API_GATEWAY_INTERNAL_JWT_PRIVATE_KEY", file=sys.stderr)
        return 2

    claims = {
        "sub": args.sub,
        "tenant_id": args.tenant_id,
        "role": "system",
        "exp": int(time.time() + args.ttl_hours * 3600),
        "iss": "worldview-gateway",
        "aud": "worldview-internal",
    }
    print(jwt.encode(claims, key, algorithm="RS256"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
