import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from PIL import Image
import web_app


class ScanWorkflowTests(unittest.TestCase):
    def test_folder_scan_adds_supported_siblings_and_ignores_nested(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            Image.new('RGB', (16, 16), 'red').save(root / 'one.jpg')
            Image.new('RGB', (16, 16), 'blue').save(root / 'two.png')
            (root / 'notes.txt').write_text('not a photo')
            (root / 'nested').mkdir()
            Image.new('RGB', (16, 16)).save(root / 'nested' / 'three.jpg')
            server = web_app.ThreadingHTTPServer(('127.0.0.1', 0), web_app.Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.object(web_app, 'choose_directory', return_value=str(root)):
                    req = urllib.request.Request(f'http://127.0.0.1:{server.server_port}/api/scan', data=b'{}',
                        headers={'X-Photo-Token': web_app.TOKEN, 'Content-Type': 'application/json'})
                    with urllib.request.urlopen(req) as response:
                        result = json.load(response)
                self.assertEqual({i['name'] for i in result['items']}, {'one.jpg', 'two.png'})
                self.assertEqual(result['output'], str(root / 'PS-调色'))
                self.assertTrue(all(i['digest'] for i in result['items']))
            finally:
                server.shutdown()
                server.server_close()
                thread.join()


if __name__ == '__main__':
    unittest.main()
