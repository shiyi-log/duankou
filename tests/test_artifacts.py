from pathlib import Path
import subprocess
import sys
import unittest


class Artifacts(unittest.TestCase):
    def test_offline(self):
        root = Path(__file__).resolve().parents[1]
        subprocess.run([sys.executable, "-IB", "-m", "unittest", "discover", "-v",
                        "-s", ".github/actions/s3-artifact"], cwd=root, check=True)
