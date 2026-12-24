#!/usr/bin/env python3
"""`scout "question"`: ask the local model on the host, from inside a container.

There is no network path to the host. The question goes out as a file in /ask, which the harness
watches, and the answer comes back as a file in /answers, which the container can only read.
"""

import os
import sys
import time
import uuid

question = " ".join(sys.argv[1:]).strip()
if not question:
    sys.exit('usage: scout "Where is the upload size limit enforced?"')
name = uuid.uuid4().hex
with open(f"/ask/{name}.part", "w", encoding="utf-8") as f:
    f.write(question)
os.rename(f"/ask/{name}.part", f"/ask/{name}")
end = time.monotonic() + 110  # Claude Code stops a command after two minutes
while time.monotonic() < end:
    if os.path.exists(f"/answers/{name}"):
        with open(f"/answers/{name}", encoding="utf-8") as f:
            print(f.read())
        sys.exit()
    time.sleep(0.3)
sys.exit("The scout took too long. Search yourself this time.")
