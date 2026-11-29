"""Isolated initial random-sampling phase supervised by harness.hunt."""
import os
from pathlib import Path
import sys
import tempfile
import time

from .hunt import Hunt, parser


def main(argv=None):
    args = parser().parse_args(argv)
    args.archive = Path(args.archive)
    args.state = Path(args.state).resolve()
    args.deadline = float(os.environ['HARNESS_SEARCH_DEADLINE'])
    args.timeout = min(args.timeout, max(0.001, args.deadline - time.monotonic()))
    # The coordinator delivers saved candidates after the phase, including after a timeout.
    args.submit = False
    work = Path(os.environ['HARNESS_SAMPLING_WORK'])
    tempfile.tempdir = str(work)
    return Hunt(args, sampling_only=True).search(work)


if __name__ == '__main__':
    sys.exit(main())
