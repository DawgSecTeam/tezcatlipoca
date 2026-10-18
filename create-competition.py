#!/usr/bin/env python3
"""Entry point for the tezcatlipoca deploy pipeline."""

import deploy  # noqa: E402  (loads .env at import time)

if __name__ == "__main__":
    deploy.main()
