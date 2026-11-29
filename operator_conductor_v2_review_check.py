"""Read-only bridge to the existing owner-gated review authority.

No review record is created by this helper. A native reviewer response never
substitutes for an approval required by the original Work Contract.
"""

import argparse
import json
from pathlib import Path
import sys
import operator_contract as contracts


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--hermes-root", type=Path, required=True)
    args = p.parse_args()
    raw = sys.stdin.buffer.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("Oversized review request")
    request = json.loads(raw)
    _, contract, sha = contracts._parse_contract(request["canonicalContract"])
    if sha != request["contractSha256"]:
        raise ValueError("Contract digest mismatch")
    check = contracts._check_review(contract, sha, args.hermes_root)
    auth = contracts._check_authorization(contract)
    print(
        json.dumps(
            {
                "contractSha256": sha,
                "status": "PASS"
                if check["status"] == "PASS" and auth["status"] == "PASS"
                else "UNVERIFIED",
            }
        )
    )


if __name__ == "__main__":
    main()
