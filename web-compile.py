import ctypes
import json
import os
import queue
import shutil
import string
import subprocess
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parent
PORT = int(os.environ.get("WEB_COMPILE_PORT", "8000"))
COMPILE_TIMEOUT = int(os.environ.get("COMPILE_TIMEOUT", "300"))
TEX_EXE_CANDIDATES = [
    r"C:\texlive2029\2029\bin\windows\xelatex.exe",
    r"C:\texlive2029\2029\bin\win32\xelatex.exe",
    r"C:\texlive2029\bin\windows\xelatex.exe",
    r"C:\texlive2029\bin\win32\xelatex.exe",
]
TEX_EXE_PATH = os.environ.get(
    "TEX_EXE_PATH",
    next((path for path in TEX_EXE_CANDIDATES if os.path.isfile(path)), TEX_EXE_CANDIDATES[0]),
)
KPSEWHICH_PATH = os.environ.get(
    "KPSEWHICH_PATH",
    str(Path(TEX_EXE_PATH).with_name("kpsewhich.exe"))
    if os.path.isfile(str(Path(TEX_EXE_PATH).with_name("kpsewhich.exe")))
    else shutil.which("kpsewhich") or shutil.which("kpsewhich.exe") or "",
)
XML_EXE_PATH = os.environ.get("XML_EXE_PATH", "")
NET_SHARE_PATH = os.environ.get("NET_SHARE_PATH", "")
SKIP_DIRS = {
    name.casefold()
    for name in (
        "$RECYCLE.BIN",
        "System Volume Information",
        ".git",
        "node_modules",
        "__pycache__",
        "Windows",
        "Program Files",
        "Program Files (x86)",
        "ProgramData",
    )
}

LATEST_PDF_PATH = ""
ACTIVE_PROCESS = None
PROCESS_LOCK = threading.Lock()


def get_search_roots():
    roots = []
    configured_roots = os.environ.get("TEX_SEARCH_ROOTS", "")
    for root in configured_roots.split(os.pathsep):
        if root and os.path.isdir(root):
            roots.append(os.path.normpath(root))

    if os.name == "nt":
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        for letter in string.ascii_uppercase:
            if bitmask & 1:
                root = f"{letter}:\\"
                if root not in roots:
                    roots.append(root)
            bitmask >>= 1
    elif not roots:
        roots.append(str(Path.home()))
    return roots


def find_exact_file_on_host(filename, content):
    normalized_content = content.replace("\r\n", "\n").replace("\r", "\n")
    candidates = []

    for root_dir in get_search_roots():
        for current_root, dirs, files in os.walk(root_dir, onerror=lambda _error: None):
            dirs[:] = [name for name in dirs if name.casefold() not in SKIP_DIRS]
            if filename not in files:
                continue

            full_path = os.path.normpath(os.path.join(current_root, filename))
            candidates.append(full_path)
            try:
                with open(full_path, "r", encoding="utf-8", errors="ignore") as source:
                    disk_text = source.read().replace("\r\n", "\n").replace("\r", "\n")
                if disk_text == normalized_content:
                    return full_path
            except OSError:
                continue

    if candidates:
        return max(candidates, key=os.path.getmtime)
    return ""


def kill_process_tree(process):
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        process.kill()


def enqueue_output(pipe, output_queue):
    try:
        for chunk in iter(lambda: pipe.read(1024), b""):
            output_queue.put(chunk)
    finally:
        output_queue.put(None)


class IDEHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def log_message(self, _format, *_args):
        return

    def send_json(self, data, status=200):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        global LATEST_PDF_PATH
        path = urlsplit(self.path).path
        if path.startswith("/texlive/pdftex/"):
            prefix = "/texlive/pdftex/"
            self.serve_tex_file(unquote(path[len(prefix):]))
            return
        if path == "/pdf":
            if LATEST_PDF_PATH and os.path.isfile(LATEST_PDF_PATH):
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                with open(LATEST_PDF_PATH, "rb") as pdf:
                    self.wfile.write(pdf.read())
            else:
                self.send_error(404, "PDF not found")
            return
        if path == "/":
            self.path = "/index.html"
        super().do_GET()

    def serve_tex_file(self, requested_name):
        filename = os.path.basename(requested_name)
        if not filename or filename != requested_name or not KPSEWHICH_PATH:
            self.send_error(404, "TeX Live package not found")
            return

        try:
            result = subprocess.run(
                [KPSEWHICH_PATH, filename],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=10,
                check=False,
            )
            package_path = result.stdout.strip()
            if result.returncode != 0 or not package_path or not os.path.isfile(package_path):
                self.send_error(404, "TeX Live package not found")
                return

            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Cache-Control", "public, max-age=3600")
            self.send_header("Content-Length", str(os.path.getsize(package_path)))
            self.end_headers()
            with open(package_path, "rb") as package:
                self.wfile.write(package.read())
        except (OSError, subprocess.TimeoutExpired):
            self.send_error(404, "TeX Live package not found")

    def do_POST(self):
        global ACTIVE_PROCESS, LATEST_PDF_PATH
        path = urlsplit(self.path).path
        if path == "/stop":
            with PROCESS_LOCK:
                process = ACTIVE_PROCESS
            if process and process.poll() is None:
                kill_process_tree(process)
            self.send_json({"stopped": True})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                raise ValueError("Request body is empty.")
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
            self.send_json({"error": str(error)}, status=400)
            return

        if path == "/resolve-file":
            filename = os.path.basename(data.get("filename", ""))
            if not filename:
                self.send_json({"found": False, "path": ""})
                return
            found_path = find_exact_file_on_host(filename, data.get("content", ""))
            self.send_json({"found": bool(found_path), "path": found_path})
            return

        if path == "/compile":
            self.compile(data)
            return
        self.send_error(404)

    def compile(self, data):
        global ACTIVE_PROCESS, LATEST_PDF_PATH

        target_path = os.path.abspath(os.path.normpath(data.get("path", "")))
        content = data.get("content", "")
        mode = data.get("mode", "xml")
        work_dir = os.path.dirname(target_path)

        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

        def stream(message):
            try:
                self.wfile.write(message.encode("utf-8", errors="replace"))
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

        if not os.path.isfile(target_path) or not os.path.isdir(work_dir):
            stream(f"[Error] Invalid server file path: {target_path}\n")
            return

        if mode == "stex":
            executable = TEX_EXE_PATH
            command = [executable, "-interaction=nonstopmode", target_path]
        else:
            executable = XML_EXE_PATH
            command = [executable, target_path] if executable else []

        if mode != "stex" and NET_SHARE_PATH and os.name == "nt" and not os.path.exists("T:\\"):
            for map_command in (
                ["net", "use", "T:", "/del", "/y"],
                ["net", "use", "T:", NET_SHARE_PATH],
            ):
                result = subprocess.run(
                    map_command,
                    cwd=work_dir,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    errors="replace",
                    check=False,
                )
                if result.stdout:
                    stream(result.stdout.rstrip() + "\n")

        if not executable or not os.path.isfile(executable):
            setting = "TEX_EXE_PATH" if mode == "stex" else "XML_EXE_PATH"
            stream(f"[Error] Compiler executable not found. Configure {setting} for this computer: {executable}\n")
            return

        try:
            with open(target_path, "w", encoding="utf-8", newline="") as source:
                source.write(content)

            stream(f'{work_dir}>"{executable}" "{target_path}"\n\n')
            environment = os.environ.copy()
            environment["PYTHONUNBUFFERED"] = "1"
            process = subprocess.Popen(
                command,
                cwd=work_dir,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,
            )
            with PROCESS_LOCK:
                ACTIVE_PROCESS = process

            output_queue = queue.Queue()
            reader = threading.Thread(
                target=enqueue_output,
                args=(process.stdout, output_queue),
                daemon=True,
            )
            reader.start()
            deadline = time.monotonic() + COMPILE_TIMEOUT
            output_closed = False

            while not output_closed or process.poll() is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    kill_process_tree(process)
                    stream(f"\n[Timeout] Compilation exceeded {COMPILE_TIMEOUT} seconds.\n")
                    return
                try:
                    chunk = output_queue.get(timeout=min(0.25, remaining))
                except queue.Empty:
                    continue
                if chunk is None:
                    output_closed = True
                else:
                    stream(chunk.decode("utf-8", errors="replace"))

            return_code = process.wait()
            expected_pdf = os.path.splitext(target_path)[0] + ".pdf"
            if return_code == 0 and os.path.isfile(expected_pdf):
                LATEST_PDF_PATH = expected_pdf
                stream(f"\n[Exit Code: 0] PDF generated: {expected_pdf}\n__COMPILE_SUCCESS__\n")
            else:
                stream(f"\n[Exit Code: {return_code}] Compilation finished without generating PDF.\n")
        except OSError as error:
            stream(f"\n[Exception] {error}\n")
        finally:
            with PROCESS_LOCK:
                ACTIVE_PROCESS = None


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", PORT), IDEHandler)
    print(f"Web compiler serving index.html at http://localhost:{PORT}")
    print(f"Searching local drives for files named by the browser (timeout: {COMPILE_TIMEOUT}s).")
    print(f"XeLaTeX: {TEX_EXE_PATH}")
    print(f"TeX package lookup: {KPSEWHICH_PATH or 'not found (set KPSEWHICH_PATH)'}")
    if XML_EXE_PATH:
        print(f"XML compiler: {XML_EXE_PATH}")
    if NET_SHARE_PATH:
        print(f"Network share: {NET_SHARE_PATH}")
    server.serve_forever()
