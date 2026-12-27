#!/usr/bin/env python3
"""Grader entrypoint: copy PREDICTED.json to /output/PREDICTED.json."""
import os
import shutil
import sys

src = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   "PREDICTED.json")
if not os.path.exists(src):
    print("PREDICTED.json missing (bind step not done yet)")
    sys.exit(1)
out = os.environ.get("OUTPUT_DIR", "/output")
os.makedirs(out, exist_ok=True)
shutil.copyfile(src, os.path.join(out, "PREDICTED.json"))
print("copied PREDICTED.json to " + out + "/")
