#!/usr/bin/env bash
# Build the Lambda deployment folder (build/) for arm64 Python 3.13 without Docker.
# boto3 is provided by the Lambda runtime, so it is not bundled.
set -euo pipefail
cd "$(dirname "$0")"
rm -rf build && mkdir build
.venv/bin/pip install -q --target build --platform manylinux2014_aarch64 --python-version 3.13 \
  --implementation cp --only-binary=:all: -r requirements.txt
cp store.py poller.py server.py lambda_handler.py scoring.py digest.py classifier.py sources.json build/
find build -name '__pycache__' -type d -prune -exec rm -rf {} +
# Do NOT delete *.dist-info: the mcp SDK reads package metadata (e.g. httpx2) at import time, and
# stripping it makes the Lambda fail with "No package metadata was found" (found the hard way).
.venv/bin/python -I -c "
import sys; sys.path.insert(0, 'build')
import importlib.metadata as m
for p in ('mcp', 'httpx2', 'pydantic', 'starlette', 'anyio', 'defusedxml'):
    m.version(p)
print('package metadata check ok')"
echo "build size: $(du -sh build | cut -f1) (Lambda unzipped limit is 250 MB)"
