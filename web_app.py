"""Local-only photo editor. Launched by start_photo_tool.cmd."""
import io
import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageOps
import adjust

HERE = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent))
TOKEN = secrets.token_urlsafe(32)
TEMP = tempfile.TemporaryDirectory(prefix='photo-editor-')
ITEMS = {}
jobs = {}


def create_job():
    resume = threading.Event()
    resume.set()
    return {'done': False, 'current': '', 'results': [], 'paused': False, 'resume': resume}


def public_state(state):
    return {k: v for k, v in state.items() if k != 'resume'}


def choose_dialog(kind):
    result = Path(TEMP.name) / (uuid.uuid4().hex + '.json')
    command = [sys.executable]
    if not getattr(sys, 'frozen', False):
        command.append(str(Path(__file__).resolve()))
    command += ['--dialog', kind, str(result)]
    try:
        p = subprocess.run(command, timeout=300, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if p.returncode or not result.exists():
            raise RuntimeError('无法打开系统选择窗口')
        return json.loads(result.read_text(encoding='utf-8'))
    finally:
        result.unlink(missing_ok=True)


def choose_files():
    return choose_dialog('files')


def choose_directory():
    return choose_dialog('directory')


def add_item(path, name=None, origin='folder'):
    path = Path(path).resolve()
    if not path.is_file() or path.suffix.lower() not in adjust.EXTENSIONS:
        raise ValueError('不是支持的图片文件')
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    key = uuid.uuid4().hex
    ITEMS[key] = {'path': path, 'name': name or path.name, 'origin': origin}
    return {'id': key, 'name': name or path.name, 'bytes': path.stat().st_size,
            'digest': digest.hexdigest(), 'uploaded': origin == 'upload'}


def scan_folder(parent):
    return [add_item(p) for p in sorted(parent.iterdir()) if p.is_file() and p.suffix.lower() in adjust.EXTENSIONS]


def measure_center(path, target):
    with Image.open(path) as img:
        img.draft('RGB', (640, 640))
        img = ImageOps.exif_transpose(img)
        luma = adjust.center_luma(img)
    return luma, adjust.brightness_for_luma(luma, target)


def options(data):
    vals = {k: float(data[k]) for k in ('brightness', 'contrast', 'vibrance', 'saturation')}
    if any(not 0 <= v <= 100 for v in vals.values()):
        raise ValueError('调色参数必须在 0–100 范围内')
    return SimpleNamespace(**vals)


def render(item, opts):
    tmp = Path(TEMP.name) / (uuid.uuid4().hex + '.png')
    try:
        adjust.process(item['path'], tmp, opts)
        with Image.open(tmp) as im:
            im.load()
            return im.copy(), im.info.get('icc_profile')
    finally:
        tmp.unlink(missing_ok=True)


def encode(im, icc, target):
    if im.mode != 'RGB':
        raise ValueError('JPEG 不支持透明度；请改用 PNG 输出')
    lo, hi, best = 1, 95, None
    while lo <= hi:
        q = (lo + hi) // 2
        buf = io.BytesIO()
        kwargs = dict(format='JPEG', quality=q, subsampling=0, optimize=True, progressive=True)
        if icc:
            kwargs['icc_profile'] = icc
        im.save(buf, **kwargs)
        data = buf.getvalue()
        if len(data) <= target:
            best = (q, data)
            lo = q + 1
        else:
            hi = q - 1
    if best is None:
        raise ValueError('目标太小：保持原始像素尺寸无法满足上限')
    return best


def run_job(job, data):
    state = jobs[job]
    try:
        ids = data['ids']
        opts = options(data)
        out = Path(data['output']).expanduser()
        if not out.is_absolute():
            raise ValueError('输出目录必须使用绝对路径')
        out.mkdir(parents=True, exist_ok=True)
        kind = data['format']
        if kind not in ('jpeg', 'png'):
            raise ValueError('不支持的输出格式')
        mb = float(data['max_mb'])
        if not 0.05 <= mb <= 100:
            raise ValueError('大小上限必须在 0.05–100 MB 之间')
        auto_target = data.get('auto_target')
        if auto_target is not None:
            auto_target = float(auto_target)
            if not 0.01 <= auto_target <= 0.99:
                raise ValueError('目标中心亮度必须在 1–99% 之间')
        for key in ids:
            state['resume'].wait()
            state['paused'] = False
            item = ITEMS[key]
            try:
                state['current'] = item['name']
                if item.get('brightness') is None and auto_target is not None:
                    item['center'], item['brightness'] = measure_center(item['path'], auto_target)
                item_opts = opts
                if item.get('brightness') is not None:
                    item_opts = SimpleNamespace(**{**vars(opts), 'brightness': item['brightness']})
                ext = '.jpg' if kind == 'jpeg' else '.png'
                dest = out / (Path(item['name']).stem + ext)
                if dest.exists():
                    raise FileExistsError('输出文件已存在，已跳过')
                im, icc = render(item, item_opts)
                if kind == 'jpeg':
                    q, payload = encode(im, icc, int(mb * 1_000_000))
                else:
                    buf = io.BytesIO(); im.save(buf, format='PNG', **({'icc_profile': icc} if icc else {})); payload = buf.getvalue(); q = None
                with dest.open('xb') as f:
                    f.write(payload)
                state['results'].append({'name': item['name'], 'ok': True, 'output': str(dest), 'bytes': len(payload), 'quality': q})
            except Exception as exc:
                state['results'].append({'name': item['name'], 'ok': False, 'error': str(exc)})
    except Exception as exc:
        state['error'] = str(exc)
    finally:
        state['done'] = True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, data, status=200, content='application/json; charset=utf-8'):
        if isinstance(data, (dict, list)):
            data = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(status); self.send_header('Content-Type', content); self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store'); self.send_header('X-Content-Type-Options', 'nosniff'); self.end_headers(); self.wfile.write(data)

    def auth(self):
        return secrets.compare_digest(self.headers.get('X-Photo-Token', ''), TOKEN)

    def do_GET(self):
        if self.path == '/':
            return self.send((HERE / 'web.html').read_bytes(), content='text/html; charset=utf-8')
        if not self.auth():
            return self.send({'error': '未经授权'}, 403)
        try:
            url = urllib.parse.urlsplit(self.path)
            if url.path == '/api/status':
                return self.send(public_state(jobs[urllib.parse.parse_qs(url.query)['id'][0]]))
            self.send({'error': '未知请求'}, 404)
        except Exception as e:
            self.send({'error': str(e)}, 400)

    def do_POST(self):
        if not self.auth():
            return self.send({'error': '未经授权'}, 403)
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if length < 0 or length > 200_000_000:
                raise ValueError('文件过大')
            if self.path == '/api/upload':
                name = Path(urllib.parse.unquote(self.headers.get('X-Filename', ''))).name
                if Path(name).suffix.lower() not in adjust.EXTENSIONS:
                    raise ValueError('不支持的文件类型')
                path = Path(TEMP.name) / (uuid.uuid4().hex + Path(name).suffix)
                with path.open('xb') as f:
                    remaining = length
                    while remaining:
                        chunk = self.rfile.read(min(1024 * 1024, remaining))
                        if not chunk: raise ValueError('文件上传不完整')
                        f.write(chunk); remaining -= len(chunk)
                return self.send(add_item(path, name, origin='upload'))
            data = json.loads(self.rfile.read(length) or b'{}')
            if self.path == '/api/default':
                import ctypes
                buf = ctypes.create_unicode_buffer(32768)
                desktop = Path.home() / 'Desktop'
                if os.name == 'nt' and ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf) == 0:
                    desktop = Path(buf.value)
                return self.send({'output': str(desktop / 'PS-调色')})
            if self.path == '/api/folder':
                return self.send({'output': choose_directory()})
            if self.path == '/api/scan':
                selected = choose_directory()
                if not selected: return self.send({'items': []})
                parent = Path(selected)
                return self.send({'items': scan_folder(parent), 'output': str(parent / 'PS-调色')})
            if self.path == '/api/shutdown':
                if any(not j['done'] for j in jobs.values()):
                    raise ValueError('处理进行中，不能关闭')
                self.send({'ok': True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            if self.path == '/api/select':
                files = choose_files()
                if not files: return self.send({'items': []})
                parent = Path(files[0]).parent
                if data.get('scan'):
                    return self.send({'items': scan_folder(parent), 'output': str(parent / 'PS-调色')})
                return self.send({'items': [add_item(p) for p in files], 'output': str(parent / 'PS-调色')})
            if self.path == '/api/siblings':
                item = ITEMS[data['id']]
                if item.get('origin') == 'upload':
                    raise ValueError('拖入的照片无法得知原文件夹；请用“扫描文件夹并添加”')
                parent = item['path'].parent
                return self.send({'items': scan_folder(parent), 'folder': str(parent)})
            if self.path == '/api/center-brightness':
                target = float(data.get('target', 0.5))
                if not 0.01 <= target <= 0.99:
                    raise ValueError('目标中心亮度必须在 1–99% 之间')
                results = []
                for key in data['ids']:
                    item = ITEMS[key]
                    try:
                        item['center'], item['brightness'] = measure_center(item['path'], target)
                        results.append({'id': key, 'center': item['center'], 'brightness': item['brightness']})
                    except Exception as exc:
                        results.append({'id': key, 'error': str(exc)})
                return self.send({'items': results})
            if self.path == '/api/clear-brightness':
                for key in data['ids']:
                    ITEMS[key].pop('center', None)
                    ITEMS[key].pop('brightness', None)
                return self.send({'ok': True})
            if self.path == '/api/pause':
                state = jobs[data['job']]
                if state['done']:
                    raise ValueError('任务已结束')
                state['paused'] = True
                state['resume'].clear()
                return self.send(public_state(state))
            if self.path == '/api/resume':
                state = jobs[data['job']]
                if state['done']:
                    raise ValueError('任务已结束')
                state['resume'].set()
                state['paused'] = False
                return self.send(public_state(state))
            if self.path == '/api/preview':
                item = ITEMS[data['id']]
                with Image.open(item['path']) as src:
                    original = ImageOps.exif_transpose(src).convert('RGB'); original.thumbnail((720, 480))
                opts = options(data)
                auto_target = data.get('auto_target')
                if item.get('brightness') is None and auto_target is not None:
                    auto_target = float(auto_target)
                    if not 0.01 <= auto_target <= 0.99:
                        raise ValueError('目标中心亮度必须在 1–99% 之间')
                    item['center'], item['brightness'] = measure_center(item['path'], auto_target)
                if item.get('brightness') is not None:
                    opts = SimpleNamespace(**{**vars(opts), 'brightness': item['brightness']})
                edited, icc = render(item, opts)
                quality = None
                size = None
                if data.get('format') == 'jpeg':
                    target = float(data.get('max_mb', 5))
                    if not 0.05 <= target <= 100: raise ValueError('大小上限必须在 0.05–100 MB 之间')
                    quality, payload = encode(edited, icc, int(target * 1_000_000))
                    size = len(payload)
                    edited = Image.open(io.BytesIO(payload)); edited.load()
                edited.thumbnail((720, 480))
                images = []
                import base64
                for image in (original, edited.convert('RGB')):
                    b = io.BytesIO(); image.save(b, format='JPEG', quality=88); images.append(base64.b64encode(b.getvalue()).decode())
                return self.send({'original': images[0], 'edited': images[1], 'bytes': size,
                                  'quality': quality, 'brightness': opts.brightness,
                                  'center': item.get('center')})
            if self.path == '/api/run':
                if not data.get('ids'): raise ValueError('请先添加照片')
                job = uuid.uuid4().hex; jobs[job] = create_job()
                threading.Thread(target=run_job, args=(job, data), daemon=True).start()
                return self.send({'job': job})
            self.send({'error': '未知请求'}, 404)
        except Exception as e:
            self.send({'error': str(e)}, 400)


def main():
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    url = f'http://127.0.0.1:{server.server_port}/#{TOKEN}'
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close(); TEMP.cleanup()


def self_test(result_file):
    # Exercises the actual bundled image pipeline and Tk runtime without UI.
    import tkinter
    tkinter.Tcl().eval('info patchlevel')
    if not (HERE / 'web.html').is_file():
        raise RuntimeError('缺少网页资源')
    with tempfile.TemporaryDirectory(prefix='photo-app-smoke-') as directory:
        root = Path(directory)
        source = root / 'input.jpg'
        Image.new('RGB', (240, 160), (105, 125, 160)).save(source)
        item = add_item(source)
        luma, brightness = measure_center(source, 0.5)
        if not (0 <= luma <= 1 and 0 <= brightness <= 100):
            raise RuntimeError('中心亮度计算失败')
        output = root / 'out'
        job = uuid.uuid4().hex
        jobs[job] = create_job()
        run_job(job, dict(ids=[item['id']], output=str(output), format='jpeg', max_mb=0.1,
                          brightness=40, contrast=20, vibrance=20, saturation=10))
        result = jobs[job]['results']
        if len(result) != 1 or not result[0]['ok'] or result[0]['bytes'] > 100_000:
            raise RuntimeError('打包后的图片处理测试失败')
        with Image.open(result[0]['output']) as image:
            image.load()
            if image.size != (240, 160): raise RuntimeError('输出尺寸不一致')
    Path(result_file).write_text('PASS', encoding='utf-8')


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--self-test':
        self_test(sys.argv[2])
    elif len(sys.argv) == 4 and sys.argv[1] == '--dialog':
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk(); root.withdraw(); root.attributes('-topmost', True)
        if sys.argv[2] == 'files':
            value = list(filedialog.askopenfilenames(title='选择照片', filetypes=[('照片', '*.jpg *.jpeg *.png *.tif *.tiff *.webp')]))
        elif sys.argv[2] == 'directory':
            value = filedialog.askdirectory(title='选择照片文件夹或输出文件夹')
        else:
            raise ValueError('未知对话框类型')
        Path(sys.argv[3]).write_text(json.dumps(value, ensure_ascii=True), encoding='utf-8')
        root.destroy()
    else:
        main()
