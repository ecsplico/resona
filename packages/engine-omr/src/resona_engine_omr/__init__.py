"""Form OMR for Resona: scanned hand-filled paper forms to per-field marks (job kind ``omr``).

Deliberately NOT registered in the ``resona.engines`` entry-point group: that group
asserts the audio ``Transcriber`` protocol. CPU only, offline, no model weights.
"""

from .bundle import MAX_FILES, MAX_PIXELS, MAX_TOTAL_BYTES, InvalidOmrBundle
from .calibration import CALIBRATION
from .convert import convert_omr

__all__ = ["CALIBRATION", "MAX_FILES", "MAX_PIXELS", "MAX_TOTAL_BYTES", "InvalidOmrBundle", "convert_omr"]
