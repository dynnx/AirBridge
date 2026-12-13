"""``python -m airbridge`` starts the tray application."""
import sys

from airbridge.app.main import main

raise SystemExit(main(sys.argv))
