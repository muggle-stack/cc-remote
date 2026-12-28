"""What starting the Wrapper loads."""
from pathlib import Path
import subprocess
import sys


def test_wrapper_start_skips_the_unused_httpx_command_line_client():
    probe = ("import sys, cc_remote.wrapper.__main__, httpx; "
             "print(sorted({'rich', 'pygments', 'click'} & set(sys.modules)), bool(httpx.AsyncClient))")
    result = subprocess.run([sys.executable, "-c", probe], cwd=Path(__file__).parents[1],
                            capture_output=True, text=True, check=True)
    assert result.stdout.split()[-1] == "True"
    assert "rich" not in result.stdout and "pygments" not in result.stdout
