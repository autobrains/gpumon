import os
import sys

# Tests import the repo's top-level modules (earlyoom_alerts, hostmon, ...).
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
