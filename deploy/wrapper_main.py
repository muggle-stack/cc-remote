"""Start the Wrapper from the immutable release selected by its service."""
import os
from pathlib import Path
import runpy
import sys


def main() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    if filename := os.environ.pop('CC_REMOTE_WRAPPER_LOG_FILE', None):
        from cc_remote.log import enable_wrapper_log_rotation
        enable_wrapper_log_rotation(filename)
    runpy.run_module('cc_remote.wrapper', run_name='__main__')


if __name__ == '__main__':
    main()
