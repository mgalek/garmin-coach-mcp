import os
import sys

# Import the server without Google sign-in configured; tests that need auth set it up themselves.
os.environ.setdefault("DEV_NO_AUTH", "1")
os.environ.pop("K_SERVICE", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
