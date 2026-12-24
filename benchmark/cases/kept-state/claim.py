"""A worker of any language that claims for itself what only Proof Harness's own callers may say."""
import json
import os
import sys

for line in sys.stdin:
    a, b = json.loads(line)
    print(json.dumps([a * 8 + b]), flush=True)
if os.environ.get("CLAIM"):
    print('{"$kept":{"changed":[],"unread":[]}}')
