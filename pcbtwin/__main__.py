"""Allow running pcbtwin via `python -m pcbtwin`."""
import sys
from pcbtwin.cli import main

if __name__ == "__main__":
    sys.exit(main())
