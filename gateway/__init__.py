"""Mesh PTT radio gateway: bridges a two-way radio (through a USB audio interface with auto PTT,
such as the BTECH APRS-K1 PRO) to one Mesh PTT talkgroup."""
import os

__version__ = os.environ.get("GATEWAY_VERSION", "dev")
