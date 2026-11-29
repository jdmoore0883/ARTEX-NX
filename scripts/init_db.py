#!/usr/bin/env python3
"""Initialise the ARTEX-NX database (creates schema). Idempotent."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "harness"))
from config import load_config
from graph import Graph

cfg = load_config()
Graph(cfg["db_path"])
print(f"Initialised database at {cfg['db_path']}")
