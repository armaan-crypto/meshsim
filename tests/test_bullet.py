import subprocess
import sys


def test_import_and_connect_keep_stdio_clean():
    # Run in a fresh interpreter so PyBullet's import banner is included.
    code = "from meshsim._bullet import new_client; new_client().disconnect(); print('ready')"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert result.stdout == "ready\n"
    assert result.stderr == ""
