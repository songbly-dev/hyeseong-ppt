#!/usr/bin/env python3
"""maro-ppt 저장 서버 — 덱을 고치는 즉시 원본 파일에 저장되게 한다.

브라우저는 file:// 로 연 파일에 스스로 쓸 수 없다. 이 서버로 덱을 열면
본문 편집을 원본에 저장한다. 목차는 JSON만 갱신한다. 파일 고르기 창이 없다.

  python3 serve.py --open "덱.html"   # 서버가 없으면 띄우고, 덱을 브라우저로 연다
  python3 serve.py --stop             # 서버 끄기

- 127.0.0.1 에서만 듣는다. 홈 폴더 아래 .html 만 읽고 쓴다.
- 같은 출처와 작업용 헤더를 확인한다. 프록시 뒤에 노출하지 않는다.
- 본문 저장은 읽었을 때의 파일 버전을, 목차 저장은 배치 버전을 확인한다.
- 목차와 본문 쓰기는 같은 파일 잠금을 사용하며 원본 파일을 한 번에 교체한다.
"""
import fcntl
import http.server
import json
import os
import signal
import subprocess
import sys
import time
import urllib.parse
import urllib.request

import deck_state

PORT = int(os.environ.get("MARO_PPT_PORT", "18768"))
ROOT = os.path.realpath(os.path.expanduser("~"))


def resolve(url_path):
    path = urllib.parse.unquote(url_path).lstrip("/")
    if "\0" in path:
        return None
    p = os.path.realpath(os.path.join(ROOT, path))
    if not (p == ROOT or p.startswith(ROOT + os.sep)) or not p.lower().endswith((".html", ".htm")):
        return None
    return p


class H(http.server.BaseHTTPRequestHandler):
    timeout = 15

    def local_request(self, write=False):
        origin = f"http://127.0.0.1:{PORT}"
        return (self.headers.get_all("Host") == [f"127.0.0.1:{PORT}"]
                and self.headers.get("Sec-Fetch-Site", "same-origin") != "cross-site"
                and (not write or self.headers.get_all("Origin") == [origin]))

    def log_message(self, *a):
        pass

    def send(self, code, body=b"", ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self.local_request():
            return self.send(403, {"error": "loopback host required"})
        u = urllib.parse.urlparse(self.path)
        if u.path == "/__maro/ping":
            return self.send(200, {"ok": True, "root": ROOT, "pid": os.getpid()})
        if u.path == "/__maro/stat":
            p = resolve(urllib.parse.parse_qs(u.query).get("p", [""])[0])
            if not p or not os.path.isfile(p):
                return self.send(404, {"error": "not found"})
            st = os.stat(p)
            return self.send(200, {"mtime": int(st.st_mtime_ns // 1_000_000), "revision": deck_state.revision(st)})
        p = resolve(u.path)
        if not p or not os.path.isfile(p):
            return self.send(404, b"not found", "text/plain")
        if u.query == "__deck_state=1":
            if self.headers.get_all("X-Deck-State") != ["1"]:
                return self.send(403, {"error": "X-Deck-State header required"})
            return self.send(200, {"writable": True})
        data, st = deck_state.snapshot(p)
        if b'meta[name="deck-state-server"]' in data:
            data = deck_state.mark_html(data, "local", deck_state.revision(st))
        self.send(200, data, "text/html; charset=utf-8")

    def do_PATCH(self):
        u = urllib.parse.urlparse(self.path)
        if (not self.local_request(write=True) or u.query != "__deck_state=1"
                or self.headers.get_all("X-Deck-State") != ["1"]
                or self.headers.get_content_type() != "application/json"):
            return self.send(403, {"error": "same-origin state request required"})
        p = resolve(u.path)
        if not p or not os.path.isfile(p):
            return self.send(404, {"error": "not found"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= deck_state.LIMIT:
                return self.send(413, {"error": "invalid body size"})
            body = self.rfile.read(size)
            if len(body) != size:
                return self.send(400, {"error": "incomplete request"})
            result = deck_state.patch(p, json.loads(body))
        except (ValueError, RecursionError):
            return self.send(400, {"error": "invalid deck state"})
        except deck_state.Conflict:
            return self.send(409, {"error": "changed on disk"})
        except OSError:
            return self.send(503, {"error": "file could not be saved"})
        self.send(200, result)

    def do_PUT(self):
        if not self.local_request(write=True) or self.headers.get_all("X-Maro") != ["1"]:
            return self.send(403, {"error": "same-origin editor required"})
        p = resolve(urllib.parse.urlparse(self.path).path)
        if not p or not os.path.isfile(p):
            return self.send(404, {"error": "not found"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 128 * 1024 * 1024:
                return self.send(413, {"error": "invalid body size"})
            data = self.rfile.read(size)
            if len(data) != size or not data.strip():
                return self.send(400, {"error": "incomplete or empty body"})
            with deck_state.lock_file(p):
                current, before = deck_state.snapshot(p)
                file_revision = self.headers.get("X-Base-Revision")
                if file_revision:
                    if file_revision != deck_state.revision(before):
                        raise deck_state.Conflict()
                elif self.headers.get("X-Base-Mtime") != str(before.st_mtime_ns // 1_000_000):
                    raise deck_state.Conflict()
                if b'meta[name="deck-state-server"]' in current:
                    if not file_revision:
                        raise deck_state.Conflict()
                    # The PATCH endpoint owns order, visibility, and groups. A body edit
                    # must not replace them with a browser draft or stale values.
                    disk, _ = deck_state.state_block(current)
                    incoming, _ = deck_state.state_block(data)
                    data = data[:incoming.start(2)] + disk[2] + data[incoming.end(2):]
                after = deck_state.replace_file(p, data, before)
        except ValueError:
            return self.send(400, {"error": "invalid editor request"})
        except deck_state.Conflict:
            return self.send(409, {"error": "changed on disk"})
        except OSError:
            return self.send(503, {"error": "file could not be saved"})
        self.send(200, {"mtime": int(after.st_mtime_ns // 1_000_000), "revision": deck_state.revision(after)})


def running(pid=None):
    try:
        local = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with local.open(f"http://127.0.0.1:{PORT}/__maro/ping", timeout=1) as response:
            status = json.load(response)
            return status.get("ok") and (pid is None or status.get("pid") == pid)
    except Exception:
        return False


def url_for(path):
    p = os.path.realpath(path)
    if not p.startswith(ROOT + os.sep):
        sys.exit(f"홈 폴더 밖의 파일은 열 수 없습니다: {p}")
    rel = os.path.relpath(p, ROOT)
    return f"http://127.0.0.1:{PORT}/" + "/".join(urllib.parse.quote(s) for s in rel.split(os.sep))


def main():
    a = sys.argv[1:]
    if a[:1] == ["--serve"]:
        with open(deck_state.lock_directory() / f"server-{PORT}.pid", "a+") as pidfile:
            fcntl.flock(pidfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with http.server.ThreadingHTTPServer(("127.0.0.1", PORT), H) as server:
                pidfile.seek(0)
                pidfile.truncate()
                pidfile.write(str(os.getpid()))
                pidfile.flush()
                server.serve_forever()
    elif a[:1] == ["--stop"]:
        with open(deck_state.lock_directory() / f"server-{PORT}.pid", "a+") as pidfile:
            try:
                fcntl.flock(pidfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pidfile.seek(0)
                pid = pidfile.read().strip()
                if pid.isdecimal() and int(pid) > 1 and running(int(pid)):
                    try:
                        os.kill(int(pid), signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    else:
                        print("stopped")
                        return
            if running():
                sys.exit("이 포트의 이전 저장 서버는 실행할 때 사용한 버전에서 중지하세요.")
            print("not running")
    elif a[:1] == ["--open"] and len(a) == 2:
        if not running():
            subprocess.Popen([sys.executable, os.path.abspath(__file__), "--serve"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            for _ in range(50):
                if running():
                    break
                time.sleep(0.1)
            else:
                sys.exit(f"저장 서버를 시작하지 못했습니다. 포트 {PORT}를 확인하거나 MARO_PPT_PORT로 다른 포트를 지정하세요.")
        u = url_for(a[1])
        print(u)
        if sys.platform == "darwin":
            subprocess.run(["open", u])
        else:
            import webbrowser
            webbrowser.open(u)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
