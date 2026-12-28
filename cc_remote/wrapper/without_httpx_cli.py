"""Imported before anything that imports httpx.

httpx imports its command line client (click, rich, pygments) from the package
root whenever those are installed. The Wrapper never runs it, and httpx already
treats the module being unavailable as normal.
"""
import sys

sys.modules.setdefault("httpx._main", None)
