import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hardware_readonly.source import SourceCache
from hardware_readonly.wire import Wire
from product_model import ProductModel
from local_log.http import handle


class LogStateRequest:
    command = 'GET'
    path = '/api/local-log/state'
    def trusted(self, writing=False):
        return writing
    def send(self, result, code=200):
        self.code, self.result = code, result


class CalibrationTests(unittest.TestCase):
    def test_raw_display_still_publishes_independent_calibration_and_recalls_it_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            options = dict(recording_dir=root/'log', settings_path=root/'.runtime/settings.json', simulation=True, sim_channels=1)
            model = ProductModel(**options)
            model.configure(dict(model.settings, resistance_reading_mode=False))
            request = LogStateRequest()
            request.server = type('Server', (), {'sim': model})()
            try:
                model._connect()
                raw = model.snapshot()
                coeff = raw['thermistor_coefficients']
                self.assertEqual(set(coeff), {'1'})
                self.assertAlmostEqual(coeff['1'][1], 1/3950, places=10)
                self.assertFalse(raw['channels'][0].get('temperature_from_resistance'))
                handle(request)
                self.assertEqual(request.result['thermistor_coefficients'], coeff)
                source = SourceCache()
                source.accept(json.loads(json.dumps(dict(raw, simulation=False))))
                wire = Wire(source)
                self.assertEqual(wire.frame()['frame']['thermistor_coefficients'], coeff)
            finally:
                model.daily_log.close()
                model.driver.close()

            model = ProductModel(**options)
            try:
                self.assertEqual(model.snapshot()['thermistor_coefficients'], coeff)
                # A different serial number on the same COM cannot inherit it.
                query = model.driver.fake.query
                def changed(cmd):
                    if cmd == '*IDN?':
                        return 'Arroyo 5240 DIFFERENT 1.0 0'
                    if cmd == 'TEC:CONST?':
                        return '0,0,0'
                    return query(cmd)
                with patch.object(model.driver.fake, 'query', side_effect=changed):
                    model._connect()
                self.assertEqual(model.snapshot()['thermistor_coefficients'], {})
                self.assertEqual(model.driver.parameter_write_attempts, 0)
            finally:
                model.daily_log.close()
                model.driver.close()
            four = ProductModel(**dict(options,sim_channels=4))
            try:
                four._connect()
                self.assertEqual(four.snapshot()['thermistor_coefficients'], {})
                self.assertNotIn('TEC:CONST?', four.driver.fake.queries)
            finally:
                four.daily_log.close()
                four.driver.close()
