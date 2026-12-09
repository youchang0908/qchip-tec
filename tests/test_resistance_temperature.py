import csv
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from hardware_control.ui_preferences import UiPreferences
from hardware_readonly.source import SourceCache
from local_log.csv_mirror import META
from product_driver import FakeProductArroyo
from product_model import ProductModel
from settings_commit import commit


class ResistanceTemperatureTests(unittest.TestCase):
    def test_live_and_bridge_use_active_constants_and_raw_history_keeps_instrument_T(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kwargs = dict(recording_dir=root/'log', settings_path=root/'runtime'/'settings.json',
                          simulation=True, sim_channels=1)
            model = ProductModel(**kwargs)
            driver = model.driver
            query = driver.fake.query
            responses = {'TEC:CONST?': '1.19234, 2.2681, 1.1234', 'TEC:R?': '12.128', 'TEC:T?': '19.38'}
            def instrument(cmd):
                return responses[cmd] if cmd in responses else query(cmd)
            self.addCleanup(driver.close)
            with patch.object(driver.fake, 'query', side_effect=instrument):
                try:
                    model.configure(dict(model.settings, log_enabled=True))
                    model._connect()
                    raw = model.snapshot()
                    bridge = SourceCache()
                    bridge.accept(json.loads(json.dumps(dict(raw, simulation=False))))  # Offline wire fixture.
                    for frame in (raw, bridge.snapshot(), model.controller.telemetry(model.local_ctx)):
                        for channel in (frame['channels'][0], frame['samples'][-1]['channels'][0]):
                            self.assertEqual(channel['temperature'], 19.376)
                            self.assertIs(channel['temperature_from_resistance'], True)
                            self.assertNotIn('instrument_temperature', channel)
                    model.daily_log.store.flush()
                    model.daily_log.mirror.flush()
                    row = model.daily_log.store.query(0, 253402300799999, 1)['rows'][0]
                    self.assertEqual((row['temperature_c'], row['resistance_kohm']), (19.38, 12.128))
                    path, = list(model.daily_log.directory.glob('*.csv'))
                    with path.open(encoding='utf-8-sig', newline='') as stream:
                        reader = csv.reader(stream)
                        for _ in META:
                            next(reader)
                        fields = next(reader)
                        values = dict(zip(fields, next(reader)))
                        self.assertEqual(float(values['temperature_c']), 19.38)
                    ui = UiPreferences(root/'runtime'/'display.json')
                    commit(model, ui, dict(settings=dict(model.settings, resistance_reading_mode=False),
                                           storage=None, preferences={'thermal_colors': True}))
                    model._accept(driver.read_channel(1))
                    latest = model.snapshot()['channels'][0]
                    self.assertEqual(latest['temperature'], 19.38)
                    self.assertFalse(latest.get('temperature_from_resistance'))
                    self.assertEqual(driver.fake.parameter_count, 0)
                finally:
                    model.daily_log.close()
            reopened = ProductModel(**kwargs)
            try:
                self.assertFalse(reopened.settings['resistance_reading_mode'])
                self.assertFalse(reopened.driver.resistance_reading_mode)
            finally:
                reopened.daily_log.close()

    def test_bad_or_inconsistent_readback_falls_back_to_native_temperature(self):
        driver = FakeProductArroyo(1)
        driver.open()
        self.addCleanup(driver.close)
        query = driver.fake.query
        cases = [('NaN,1,0', '12.128'), ('1,2', '12.128'), ('0,0,0','12.128'),
                 ('1,2,3','12.128'), ('1.19234,2.2681,1.1234', '0'),
                 ('1.19234,2.2681,1.1234', 'NaN'), (None, '12.128')]
        for coeff, resistance in cases:
            with self.subTest(coeff=coeff, resistance=resistance):
                def instrument(cmd):
                    if cmd == 'TEC:CONST?':
                        if coeff is None:
                            raise TimeoutError('test calibration timeout')
                        return coeff
                    if cmd == 'TEC:R?':
                        return resistance
                    if cmd == 'TEC:T?':
                        return '19.38'
                    return query(cmd)
                driver.constants_due = 0
                with patch.object(driver.fake, 'query', side_effect=instrument):
                    sample = driver.read_channel(1)
                self.assertEqual(sample['temperature'], 19.38)
                self.assertFalse(sample.get('temperature_from_resistance'))

    def test_other_models_and_disabled_mode_skip_calibration_query(self):
        for count, enabled in ((4, True), (1, False)):
            driver = FakeProductArroyo(count)
            driver.resistance_reading_mode = enabled
            try:
                driver.open()
                sample = driver.read_channel(1)
                self.assertNotIn('TEC:CONST?', driver.fake.queries)
                self.assertFalse(sample.get('temperature_from_resistance'))
            finally:
                driver.close()
