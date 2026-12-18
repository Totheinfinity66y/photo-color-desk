import json
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw
import adjust
import web_app


def post(port, path, payload):
    req = urllib.request.Request(
        f'http://127.0.0.1:{port}{path}', data=json.dumps(payload).encode(),
        headers={'X-Photo-Token': web_app.TOKEN, 'Content-Type': 'application/json'})
    with urllib.request.urlopen(req) as response:
        return json.load(response)


def get(port, path):
    req = urllib.request.Request(f'http://127.0.0.1:{port}{path}',
                                 headers={'X-Photo-Token': web_app.TOKEN})
    with urllib.request.urlopen(req) as response:
        return json.load(response)


class ServerTestCase(unittest.TestCase):
    def setUp(self):
        web_app.ITEMS.clear()
        web_app.jobs.clear()
        self.server = web_app.ThreadingHTTPServer(('127.0.0.1', 0), web_app.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class ScanWorkflowTests(ServerTestCase):
    def test_folder_scan_adds_supported_siblings_and_ignores_nested(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            Image.new('RGB', (16, 16), 'red').save(root / 'one.jpg')
            Image.new('RGB', (16, 16), 'blue').save(root / 'two.png')
            (root / 'notes.txt').write_text('not a photo')
            (root / 'nested').mkdir()
            Image.new('RGB', (16, 16)).save(root / 'nested' / 'three.jpg')
            with patch.object(web_app, 'choose_directory', return_value=str(root)):
                result = post(self.port, '/api/scan', {})
            self.assertEqual({i['name'] for i in result['items']}, {'one.jpg', 'two.png'})
            self.assertEqual(result['output'], str(root / 'PS-调色'))
            self.assertTrue(all(i['digest'] for i in result['items']))

    def test_select_with_scan_adds_whole_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            Image.new('RGB', (16, 16), 'red').save(root / 'one.jpg')
            Image.new('RGB', (16, 16), 'blue').save(root / 'two.jpg')
            with patch.object(web_app, 'choose_files', return_value=[str(root / 'one.jpg')]):
                result = post(self.port, '/api/select', {'scan': True})
            self.assertEqual({i['name'] for i in result['items']}, {'one.jpg', 'two.jpg'})

    def test_siblings_endpoint_uses_queued_item_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            Image.new('RGB', (16, 16), 'red').save(root / 'one.jpg')
            Image.new('RGB', (16, 16), 'blue').save(root / 'two.jpg')
            (root / 'nested').mkdir()
            Image.new('RGB', (16, 16)).save(root / 'nested' / 'three.jpg')
            item = web_app.add_item(root / 'one.jpg')
            result = post(self.port, '/api/siblings', {'id': item['id']})
            self.assertEqual({i['name'] for i in result['items']}, {'one.jpg', 'two.jpg'})
            self.assertEqual(Path(result['folder']), (root / 'one.jpg').resolve().parent)

    def test_uploaded_item_cannot_report_siblings(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'one.jpg'
            Image.new('RGB', (16, 16), 'red').save(source)
            item = web_app.add_item(source, origin='upload')
            with self.assertRaises(urllib.error.HTTPError) as caught:
                post(self.port, '/api/siblings', {'id': item['id']})
            self.assertEqual(caught.exception.code, 400)


class BrightnessTests(ServerTestCase):
    def test_center_luma_uses_center_region(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dark_center = root / 'dark-center.png'
            image = Image.new('RGB', (300, 300), 'white')
            ImageDraw.Draw(image).rectangle((80, 80, 220, 220), fill='black')
            image.save(dark_center)
            white = root / 'white.png'
            Image.new('RGB', (300, 300), 'white').save(white)
            dark_luma, dark_brightness = web_app.measure_center(dark_center, 0.5)
            white_luma, white_brightness = web_app.measure_center(white, 0.5)
            self.assertLess(dark_luma, 0.4)
            self.assertGreater(white_luma, 0.9)
            self.assertGreater(dark_brightness, 50)
            self.assertEqual(white_brightness, 0)

    def test_brightness_for_luma_matches_adjust_curve(self):
        self.assertEqual(adjust.brightness_for_luma(0.5, 0.5), 0)
        self.assertGreater(adjust.brightness_for_luma(0.25, 0.5), adjust.brightness_for_luma(0.4, 0.5))
        for luma in (0.3, 0.4):
            value = adjust.brightness_for_luma(luma, 0.5)
            self.assertLess(value, 100)
            mapped = luma ** (2 ** (-value / 100.0))
            self.assertAlmostEqual(mapped, 0.5, places=2)
        self.assertEqual(adjust.brightness_for_luma(0.6, 0.5), 0)
        self.assertEqual(adjust.brightness_for_luma(0.9, 0.5), 0)

    def test_endpoint_stores_per_item_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'grey.jpg'
            Image.new('RGB', (200, 200), (128, 128, 128)).save(source)
            item = web_app.add_item(source)
            result = post(self.port, '/api/center-brightness', {'ids': [item['id']], 'target': 0.5})
            self.assertIn('center', result['items'][0])
            stored = web_app.ITEMS[item['id']]
            self.assertEqual(stored['brightness'], result['items'][0]['brightness'])
            post(self.port, '/api/clear-brightness', {'ids': [item['id']]})
            self.assertNotIn('brightness', stored)


class RunControlTests(ServerTestCase):
    def _images(self, root, count):
        items = []
        for index in range(count):
            path = root / f'photo-{index}.jpg'
            Image.new('RGB', (16, 16), (30, 40, 50)).save(path)
            items.append(web_app.add_item(path))
        return items

    def test_pause_holds_job_and_resume_completes(self):
        recorded = []

        def slow_render(item, opts):
            time.sleep(0.15)
            recorded.append(opts.brightness)
            return Image.new('RGB', (16, 16), (60, 80, 100)), None

        def fake_encode(image, icc, target):
            return 80, b'x' * 1000

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(web_app, 'render', slow_render), \
                patch.object(web_app, 'encode', fake_encode):
            items = self._images(Path(tmp), 6)
            job = post(self.port, '/api/run', {
                'ids': [i['id'] for i in items], 'output': str(Path(tmp) / 'out'),
                'format': 'jpeg', 'max_mb': 5, 'brightness': 40,
                'contrast': 20, 'vibrance': 20, 'saturation': 10})['job']
            post(self.port, '/api/pause', {'job': job})
            time.sleep(0.5)
            first = get(self.port, '/api/status?id=' + job)
            time.sleep(0.4)
            second = get(self.port, '/api/status?id=' + job)
            self.assertTrue(first['paused'])
            self.assertEqual(len(first['results']), len(second['results']))
            self.assertFalse(first['done'])
            post(self.port, '/api/resume', {'job': job})
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                state = get(self.port, '/api/status?id=' + job)
                if state['done']:
                    break
                time.sleep(0.1)
            self.assertTrue(state['done'])
            self.assertEqual(len(state['results']), 6)
            self.assertTrue(all(r['ok'] for r in state['results']))

    def test_run_uses_per_item_brightness(self):
        recorded = []

        def recording_render(item, opts):
            recorded.append(opts.brightness)
            return Image.new('RGB', (16, 16)), None

        def fake_encode(image, icc, target):
            return 80, b'x' * 1000

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(web_app, 'render', recording_render), \
                patch.object(web_app, 'encode', fake_encode):
            items = self._images(Path(tmp), 2)
            web_app.ITEMS[items[0]['id']]['brightness'] = 77
            post(self.port, '/api/run', {
                'ids': [i['id'] for i in items], 'output': str(Path(tmp) / 'out'),
                'format': 'jpeg', 'max_mb': 5, 'brightness': 10,
                'contrast': 20, 'vibrance': 20, 'saturation': 10})
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and len(recorded) < 2:
                time.sleep(0.05)
            self.assertEqual(recorded, [77, 10])

    def test_auto_target_applied_to_items_without_value(self):
        recorded = []

        def recording_render(item, opts):
            recorded.append(opts.brightness)
            return Image.new('RGB', (16, 16)), None

        def fake_encode(image, icc, target):
            return 80, b'x' * 1000

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(web_app, 'render', recording_render), \
                patch.object(web_app, 'encode', fake_encode):
            items = self._images(Path(tmp), 1)
            post(self.port, '/api/run', {
                'ids': [i['id'] for i in items], 'output': str(Path(tmp) / 'out'),
                'format': 'jpeg', 'max_mb': 5, 'brightness': 10,
                'contrast': 20, 'vibrance': 20, 'saturation': 10, 'auto_target': 0.5})
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not recorded:
                time.sleep(0.05)
            stored = web_app.ITEMS[items[0]['id']]
            self.assertEqual(recorded, [stored['brightness']])
            self.assertIsNotNone(stored.get('center'))


if __name__ == '__main__':
    unittest.main()
