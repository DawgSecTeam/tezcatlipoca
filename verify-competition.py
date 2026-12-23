#!/usr/bin/env python3

import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

from verifier.cli import run  # noqa: E402

if __name__ == "__main__":
    run()
