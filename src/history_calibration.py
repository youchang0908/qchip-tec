"""Last verified 5240 thermistor calibration for this local instrument profile."""
import hashlib
import json
import logging
import math
from pathlib import Path

from profile_paths import atomic_json


def valid_coefficients(values):
    return (isinstance(values, (tuple, list)) and len(values) == 3
            and all(type(x) in (float, int) and math.isfinite(x) and abs(x) <= limit
                    for x, limit in zip(values, (.01, .001, .000001)))
            and any(values))


class HistoryCalibration:
    def __init__(self, settings_path):
        self.path = Path(settings_path).with_name('history-calibration.json') if settings_path else None
        self.identity = None
        self.coefficients = None
        if self.path and self.path.is_file():
            try:
                obj = json.loads(self.path.read_text(encoding='utf-8'))
                if (isinstance(obj, dict) and isinstance(obj.get('instrument'), str)
                        and len(obj['instrument']) == 64 and valid_coefficients(obj.get('coefficients'))):
                    self.identity = obj['instrument']
                    self.coefficients = tuple(obj['coefficients'])
            except (OSError, ValueError):
                logging.warning('Could not read the previous thermistor calibration')

    def select(self, port, model, identification):
        identity = hashlib.sha256(json.dumps([port, model, identification]).encode()).hexdigest()
        if identity != self.identity:
            self._update(identity, None)

    def remember(self, values):
        self._update(self.identity, tuple(values) if valid_coefficients(values) else None)

    def _update(self, identity, values):
        if self.identity == identity and self.coefficients == values:
            return
        self.identity, self.coefficients = identity, values
        if self.path:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                atomic_json(self.path, {'instrument': identity, 'coefficients': values})
            except OSError:
                logging.warning('Could not save the thermistor calibration', exc_info=True)

    def channels(self):
        return {'1': list(self.coefficients)} if self.coefficients else {}
