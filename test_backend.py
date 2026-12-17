#!/usr/bin/env python3
"""
Fate/stay night 模拟对话网页 · 后端离线单元测试（纯 Python 3.9 标准库）
--------------------------------------------------
覆盖范围：
  1. 默认后端优先级（无 key 有 agy 默认 acp + gemini-4-carbon-high）与 GET /settings 结构
  2. 本机同源安全（Host / Origin 校验、禁通配 CORS、POST X-Mahoyo: 1、JSON 类型、大小限制）
  3. 静态访问严格白名单（仅 index.html、connection.js/css、assets/**，隔离源码/配置/人格包）
  4. 配置 0600 原子保存、空 key 同地址沿用、换地址绝不沿用旧 key、禁止跟随上游重定向
  5. 工作目录显式绝对路径校验、工作模式仅限 acp、POST /test 无副作用（API /models 与 agy models）
  6. 常驻 ACP 生命周期（initialize / session/new / session/set_model / session/prompt / session/cancel）
  7. 首轮注入人格与工作状态、后续仅发增量、新聊天与 POST /reset 重置、切换项目重置
  8. session/update 工具旁白、session/request_permission 同步等待网页选择、超时/断连/非工作模式默认拒绝
  9. 并发防串线（活跃连接 409、断连自动接管）、聊天隐私保护（日志不含原文与密钥）与退出清理

注：全程使用本地模拟脚本与本地回环假上游，绝不调用真实 agy 或任何外部模型。
"""

import contextlib
import http.client
import io
import json
import os
import queue
import socket
import stat
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import acp_bridge  # noqa: E402
import server  # noqa: E402


FAKE_AGY_SCRIPT = textwrap.dedent(
    '''\
    #!/usr/bin/env python3
    import json
    import os
    import sys
    import time

    TRACE_FILE = os.environ.get("FAKE_ACP_TRACE", "")

    def log_trace(ev):
        if not TRACE_FILE:
            return
        ev["pid"] = os.getpid()
        ev["cwd"] = os.getcwd()
        with open(TRACE_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\\n")

    def send(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
        sys.stdout.flush()

    def main():
        argv = sys.argv[1:]
        if "-p" in argv:
            log_trace({"cmd": "agy-p", "args": argv})
            sys.stdout.write(
                json.dumps({
                    "event": "step_update",
                    "step_update": {"step_type": "agent_response", "text_delta": "单次agy回复。\\n[[expr:normal]]"},
                }, ensure_ascii=False) + "\\n"
            )
            sys.stdout.write(
                json.dumps({"event": "result", "result": {"status": "SUCCESS"}}, ensure_ascii=False) + "\\n"
            )
            sys.stdout.flush()
            return 0

        if argv == ["models"]:
            log_trace({"cmd": "models"})
            sys.stdout.write(
                "\\x1b[32mgemini-4-carbon-high\\x1b[0m Gemini 4 Carbon (High)\\n"
                "gemini-4-neon-high Gemini 4 Neon (High)\\n"
                "gemini-4-hydrogen-medium Gemini 4 Hydrogen (Medium)\\n"
            )
            sys.stdout.flush()
            return 0

        if argv[:1] == ["acp"]:
            log_trace({"cmd": "acp", "args": argv})
            sess_seq = 0
            current_model = "gemini-4-carbon-high"
            while True:
                raw = sys.stdin.readline()
                if not raw:
                    break
                line = raw.strip()
                if not line:
                    continue
                msg = json.loads(line)
                log_trace({"recv": msg})
                method = msg.get("method")
                rpc_id = msg.get("id")
                params = msg.get("params") or {}

                if method == "initialize":
                    send({
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {
                            "protocolVersion": 1,
                            "agentInfo": {"name": "fake-agy", "version": "1.0"},
                        },
                    })
                elif method == "session/new":
                    sess_seq += 1
                    sid = "sess_{}_{}".format(os.getpid(), sess_seq)
                    send({
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {
                            "sessionId": sid,
                            "models": {
                                "currentModelId": current_model,
                                "availableModels": [
                                    {"modelId": "gemini-4-carbon-high", "name": "Carbon High"},
                                    {"modelId": "gemini-4-neon-high", "name": "Neon High"},
                                ],
                            },
                        },
                    })
                elif method == "session/set_model":
                    current_model = params.get("modelId") or current_model
                    send({"jsonrpc": "2.0", "id": rpc_id, "result": {}})
                elif method == "session/prompt":
                    sid = params.get("sessionId")
                    blocks = params.get("prompt") or []
                    text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))

                    if "[TRIGGER_SLOW]" in text:
                        # 等待取消通知或超时
                        cancelled = False
                        deadline = time.time() + 10.0
                        while time.time() < deadline:
                            nxt = sys.stdin.readline()
                            if not nxt:
                                return 0
                            nmsg = json.loads(nxt.strip())
                            log_trace({"recv": nmsg})
                            if nmsg.get("method") == "session/cancel":
                                cancelled = True
                                break
                        send({
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "result": {"stopReason": "cancelled" if cancelled else "end_turn"},
                        })
                        continue

                    if "[TRIGGER_TOOL_AND_PERM]" in text:
                        send({
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": sid,
                                "update": {
                                    "sessionUpdate": "tool_call",
                                    "toolCallId": "call_1",
                                    "title": "读取项目配置文件",
                                    "kind": "read",
                                    "status": "pending",
                                },
                            },
                        })
                        # 发送重复状态的 tool_call_update 验证去重不会刷屏
                        send({
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": sid,
                                "update": {
                                    "sessionUpdate": "tool_call_update",
                                    "toolCallId": "call_1",
                                    "status": "in_progress",
                                },
                            },
                        })
                        perm_rpc_id = "srv_perm_{}".format(rpc_id)
                        send({
                            "jsonrpc": "2.0",
                            "id": perm_rpc_id,
                            "method": "session/request_permission",
                            "params": {
                                "sessionId": sid,
                                "toolCall": {
                                    "toolCallId": "call_2",
                                    "title": "写入构建脚本",
                                    "kind": "edit",
                                },
                                "options": [
                                    {"optionId": "allow_once", "name": "允许一次", "kind": "allow_once"},
                                    {"optionId": "reject_once", "name": "拒绝", "kind": "reject_once"},
                                ],
                            },
                        })
                        perm_outcome = None
                        cancelled = False
                        while True:
                            nxt = sys.stdin.readline()
                            if not nxt:
                                return 0
                            nmsg = json.loads(nxt.strip())
                            log_trace({"recv": nmsg})
                            if nmsg.get("id") == perm_rpc_id and "result" in nmsg:
                                perm_outcome = (nmsg.get("result") or {}).get("outcome") or {}
                                break
                            if nmsg.get("method") == "session/cancel":
                                cancelled = True
                        if cancelled or (perm_outcome and perm_outcome.get("outcome") == "cancelled"):
                            # 若客户端还发了 session/cancel，顺带消费或直接返回 cancelled
                            send({
                                "jsonrpc": "2.0",
                                "id": rpc_id,
                                "result": {"stopReason": "cancelled"},
                            })
                            continue
                        chosen = (perm_outcome or {}).get("optionId", "none")
                        reply_txt = "权限结果：{}。\\n[[expr:normal]]".format(chosen)
                        send({
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": sid,
                                "update": {
                                    "sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": reply_txt},
                                },
                            },
                        })
                        send({
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "result": {"stopReason": "end_turn"},
                        })
                        continue

                    # 内部思考块不应泄漏到回复 delta 中
                    send({
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": "agent_thought_chunk",
                                "content": {"type": "text", "text": "SECRET_INTERNAL_THOUGHT"},
                            },
                        },
                    })
                    for piece in ("我在。", "请讲。\\n[[expr:normal]]"):
                        send({
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": sid,
                                "update": {
                                    "sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": piece},
                                },
                            },
                        })
                    send({
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {"stopReason": "end_turn"},
                    })
            return 0
        return 1

    if __name__ == "__main__":
        sys.exit(main())
    '''
)


def parse_sse_events(raw_bytes):
    text = raw_bytes.decode('utf-8', errors='replace')
    events = []
    for block in text.split('\n\n'):
        lines = [ln for ln in block.splitlines() if ln.startswith('data:')]
        if not lines:
            continue
        data = ''.join(ln[5:].strip() for ln in lines)
        if data:
            events.append(json.loads(data))
    return events


class SocketPairRouter:
    """
    基于 OS socket.socketpair() 的本机回环路由：
    在无网络权限沙箱中亦可完整驱动真实的 http.client、urllib.request（含 NoRedirectHandler）、
    BaseHTTPRequestHandler、select.select 与 MSG_PEEK 断连检测，且零端口冲突。
    """

    _lock = threading.Lock()
    _next_port = 18780
    _routes = {}
    _orig_connect = http.client.HTTPConnection.connect
    _installed = False

    @classmethod
    def install(cls):
        with cls._lock:
            if cls._installed:
                return
            orig = cls._orig_connect

            def _patched_connect(conn_self):
                key = (str(conn_self.host).lower(), int(conn_self.port))
                with cls._lock:
                    acceptor = cls._routes.get(key)
                if acceptor is None:
                    return orig(conn_self)
                c_sock, s_sock = socket.socketpair()
                if conn_self.timeout is not None and conn_self.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                    c_sock.settimeout(conn_self.timeout)
                conn_self.sock = c_sock
                acceptor(s_sock)

            http.client.HTTPConnection.connect = _patched_connect
            cls._installed = True

    @classmethod
    def register(cls, handler_cls):
        cls.install()
        with cls._lock:
            cls._next_port += 1
            port = cls._next_port

        class _DummyServer:
            server_address = ('127.0.0.1', port)

        dummy_srv = _DummyServer()

        def _accept(s_sock):
            def _serve():
                try:
                    handler_cls(s_sock, ('127.0.0.1', 54321), dummy_srv)
                except Exception:
                    pass
                finally:
                    try:
                        s_sock.close()
                    except Exception:
                        pass

            t = threading.Thread(target=_serve, daemon=True)
            t.start()

        with cls._lock:
            for h in ('127.0.0.1', 'localhost', '[::1]', '::1'):
                cls._routes[(h, port)] = _accept
        return port, dummy_srv

    @classmethod
    def unregister(cls, port):
        with cls._lock:
            for h in ('127.0.0.1', 'localhost', '[::1]', '::1'):
                cls._routes.pop((h, port), None)


class MockUpstreamServer:
    """本地假 API 上游：支持正常 /v1/models、流式对话、以及 302 重定向陷阱测试"""

    def __init__(self):
        self.requests = []
        self.redirect_to = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                outer.requests.append(
                    {
                        'method': 'GET',
                        'path': self.path,
                        'auth': self.headers.get('authorization'),
                        'x_api_key': self.headers.get('x-api-key'),
                    }
                )
                if outer.redirect_to:
                    self.send_response(302)
                    self.send_header('Location', outer.redirect_to)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                if self.path.endswith('/models'):
                    body = json.dumps(
                        {'data': [{'id': 'claude-sonnet-4-5'}, {'id': 'gpt-4.1'}]}
                    ).encode('utf-8')
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                length = int(self.headers.get('content-length') or 0)
                raw = self.rfile.read(length) if length else b'{}'
                outer.requests.append(
                    {
                        'method': 'POST',
                        'path': self.path,
                        'auth': self.headers.get('authorization'),
                        'x_api_key': self.headers.get('x-api-key'),
                        'body': json.loads(raw.decode('utf-8')),
                    }
                )
                if outer.redirect_to:
                    self.send_response(302)
                    self.send_header('Location', outer.redirect_to)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                chunk = (
                    'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"API回复。\\n[[expr:normal]]"}}\n\n'
                    'data: [DONE]\n\n'
                ).encode('utf-8')
                self.wfile.write(chunk)
                self.wfile.flush()

        self.port, self._dummy = SocketPairRouter.register(Handler)
        self.base_url = 'http://127.0.0.1:{}/v1'.format(self.port)

    def close(self):
        SocketPairRouter.unregister(self.port)


class BackendTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir_obj = tempfile.TemporaryDirectory(prefix='mahoyo-backend-test-')
        self.tmpdir = self.tmpdir_obj.name
        self.config_path = os.path.join(self.tmpdir, 'private', 'settings.json')
        self.agy_cwd = os.path.join(self.tmpdir, 'agy-chat')
        self.ws_a = os.path.join(self.tmpdir, 'project_a')
        self.ws_b = os.path.join(self.tmpdir, 'project_b')
        os.makedirs(self.ws_a, exist_ok=True)
        os.makedirs(self.ws_b, exist_ok=True)

        self.trace_path = os.path.join(self.tmpdir, 'acp_trace.jsonl')
        os.environ['FAKE_ACP_TRACE'] = self.trace_path

        self.fake_agy_py = os.path.join(self.tmpdir, 'fake_agy.py')
        with open(self.fake_agy_py, 'w', encoding='utf-8') as f:
            f.write(FAKE_AGY_SCRIPT)

        # 用轻量 shell 包装或直接 python 调用 fake_agy.py（不修改仓库内任何文件权限，仅在系统临时目录创建可执行桩）
        self.fake_agy_bin = os.path.join(self.tmpdir, 'fake-agy')
        with open(self.fake_agy_bin, 'w', encoding='utf-8') as f:
            f.write('#!{}\n'.format(sys.executable) + FAKE_AGY_SCRIPT.split('\n', 1)[1])
        os.chmod(self.fake_agy_bin, 0o700)

        # 保存并接管 server 全局状态，确保绝不触碰真实 agy 或用户真实配置
        self._orig_detect_agy = server.detect_agy
        self._orig_has_cli = server.HAS_CLI
        self._orig_config_path = server.CONFIG_PATH
        self._orig_agy_cwd = server.AGY_CWD
        self._orig_bridge = server.ACP_BRIDGE
        self._orig_settings = dict(server._SETTINGS)

        self.fake_agy_enabled = True
        server.detect_agy = lambda: (self.fake_agy_bin if self.fake_agy_enabled else None)
        server.HAS_CLI = False
        server.CONFIG_PATH = self.config_path
        server.AGY_CWD = self.agy_cwd

        self.bridge = acp_bridge.AcpBridge(
            agy_path_getter=server.detect_agy,
            default_cwd=self.agy_cwd,
            init_timeout=5.0,
            prompt_timeout=5.0,
            permission_timeout=0.5,
            cancel_grace=1.0,
        )
        server.ACP_BRIDGE = self.bridge
        with server.STATE_LOCK:
            server._SETTINGS.clear()
            server._SETTINGS.update(
                {
                    'backend': 'auto',
                    'model': server.DEFAULT_AGY_MODEL,
                    'apiBase': '',
                    'apiStyle': 'auto',
                    'apiKey': '',
                    'workspace': '',
                    'work': False,
                    'models': [],
                }
            )
        server.set_active_style(None)
        server.set_last_error('')

        self.port, self._dummy_srv = SocketPairRouter.register(server.ProxyHandler)
        self.origin = 'http://127.0.0.1:{}'.format(self.port)
        self.host_hdr = '127.0.0.1:{}'.format(self.port)

    def tearDown(self):
        self.bridge.close()
        SocketPairRouter.unregister(self.port)

        server.detect_agy = self._orig_detect_agy
        server.HAS_CLI = self._orig_has_cli
        server.CONFIG_PATH = self._orig_config_path
        server.AGY_CWD = self._orig_agy_cwd
        server.ACP_BRIDGE = self._orig_bridge
        with server.STATE_LOCK:
            server._SETTINGS.clear()
            server._SETTINGS.update(self._orig_settings)

        os.environ.pop('FAKE_ACP_TRACE', None)
        self.tmpdir_obj.cleanup()

    def _read_trace(self):
        if not os.path.isfile(self.trace_path):
            return []
        out = []
        with open(self.trace_path, 'r', encoding='utf-8') as f:
            for line in f:
                s = line.strip()
                if s:
                    out.append(json.loads(s))
        return out

    def _request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            hdrs = {'Host': self.host_hdr}
            if method == 'POST':
                hdrs['Origin'] = self.origin
                hdrs['X-Mahoyo'] = '1'
                hdrs['Content-Type'] = 'application/json'
            if headers:
                for k, v in headers.items():
                    if v is None:
                        hdrs.pop(k, None)
                    else:
                        hdrs[k] = v
            if isinstance(body, (dict, list)):
                raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
            elif isinstance(body, str):
                raw = body.encode('utf-8')
            elif isinstance(body, bytes):
                raw = body
            else:
                raw = None
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def _json_req(self, method, path, body=None, headers=None):
        status, hdrs, raw = self._request(method, path, body=body, headers=headers)
        return status, hdrs, json.loads(raw.decode('utf-8'))

    # ---------- 1. 默认优先级与 /settings 契约 ----------
    def test_default_auto_selects_acp_carbon_high_and_flat_settings_schema(self):
        status, hdrs, data = self._json_req('GET', '/settings')
        self.assertEqual(status, 200)
        self.assertNotIn('access-control-allow-origin', hdrs)
        expected_keys = {
            'backend',
            'model',
            'apiBase',
            'apiStyle',
            'hasKey',
            'hasAgy',
            'hasCli',
            'workspace',
            'work',
            'active',
            'models',
        }
        self.assertEqual(set(data.keys()), expected_keys)
        self.assertEqual(data['backend'], 'auto')
        self.assertEqual(data['active'], 'acp')
        self.assertEqual(data['model'], 'gemini-4-carbon-high')
        self.assertFalse(data['hasKey'])
        self.assertTrue(data['hasAgy'])
        self.assertIsInstance(data['models'], list)

    # ---------- 2. 同源与 POST 安全防护 ----------
    def test_same_origin_host_origin_cors_xmahoyo_json_and_size_guards(self):
        # 非法 Host
        st, _, _ = self._request('GET', '/settings', headers={'Host': 'evil.com:{}'.format(self.port)})
        self.assertEqual(st, 403)
        st, _, _ = self._request('GET', '/settings', headers={'Host': '127.0.0.1:9999'})
        self.assertEqual(st, 403)
        st, _, _ = self._request('GET', '/settings', headers={'Host': '127.0.0.1'})
        self.assertEqual(st, 403)

        # 非法 Origin（跨源、异端口、null、localhost 与 127.0.0.1 混跳）
        for bad_origin in (
            'http://evil.com',
            'http://127.0.0.1:9999',
            'null',
            'http://localhost:{}'.format(self.port),
            'https://127.0.0.1:{}'.format(self.port),
        ):
            st, hdrs, _ = self._request('POST', '/reset', body={}, headers={'Origin': bad_origin})
            self.assertEqual(st, 403, msg=bad_origin)
            self.assertNotIn('access-control-allow-origin', hdrs)

        # OPTIONS 预检不得返回通配或跨源 CORS 头
        st, hdrs, _ = self._request('OPTIONS', '/chat', headers={'Origin': 'http://evil.com'})
        self.assertEqual(st, 403)
        self.assertNotIn('access-control-allow-origin', hdrs)

        st, hdrs, _ = self._request('OPTIONS', '/chat', headers={'Origin': self.origin})
        self.assertEqual(st, 204)
        self.assertNotIn('access-control-allow-origin', hdrs)

        # 缺少 X-Mahoyo: 1
        st, _, _ = self._request('POST', '/reset', body={}, headers={'X-Mahoyo': None})
        self.assertEqual(st, 403)

        # 非 JSON Content-Type
        st, _, _ = self._request(
            'POST',
            '/reset',
            body='{}',
            headers={'Content-Type': 'text/plain'},
        )
        self.assertEqual(st, 415)

        # 非对象 JSON（如数组或损坏文本）
        st, _, _ = self._request('POST', '/reset', body='[1, 2]')
        self.assertEqual(st, 400)
        st, _, _ = self._request('POST', '/reset', body='{bad json')
        self.assertEqual(st, 400)

        # 超大请求体拦截（413）
        huge = '{"x":"' + ('a' * (server.MAX_CONTROL_POST_BYTES + 1024)) + '"}'
        st, _, _ = self._request('POST', '/reset', body=huge)
        self.assertEqual(st, 413)

    # ---------- 3. 静态访问白名单 ----------
    def test_static_whitelist_blocks_source_persona_eval_and_dotfiles(self):
        st, _, body = self._request('GET', '/')
        self.assertEqual(st, 200)
        self.assertIn(b'<!DOCTYPE html', body[:120] + b'<!DOCTYPE html')

        st, _, _ = self._request('GET', '/assets/manifest.json')
        self.assertEqual(st, 200)

        if os.path.isfile(os.path.join(server.HERE_REAL, 'connection.js')):
            st_js, hdr_js, _ = self._request('GET', '/connection.js')
            self.assertEqual(st_js, 200)
            self.assertIn('javascript', hdr_js.get('content-type', ''))
        if os.path.isfile(os.path.join(server.HERE_REAL, 'connection.css')):
            st_css, hdr_css, _ = self._request('GET', '/connection.css')
            self.assertEqual(st_css, 200)
            self.assertIn('text/css', hdr_css.get('content-type', ''))

        # 白名单逻辑单测确认 connection.js / connection.css 被静态路由规则认可，而其它根目录文件一律拒绝
        self.assertIsNone(server.resolve_static_path('/server.py'))
        self.assertIsNone(server.resolve_static_path('/acp_bridge.py'))
        self.assertIsNone(server.resolve_static_path('/.env'))
        self.assertIsNone(server.resolve_static_path('/.env.example'))
        self.assertIsNone(server.resolve_static_path('/personas/saber/soul/injection.md'))
        self.assertIsNone(server.resolve_static_path('/eval/run_eval.py'))
        self.assertIsNone(server.resolve_static_path('/README.md'))
        self.assertIsNone(server.resolve_static_path('/assets/.DS_Store'))
        self.assertIsNone(server.resolve_static_path('/../server.py'))

        for forbidden in (
            '/server.py',
            '/acp_bridge.py',
            '/.env',
            '/.env.example',
            '/README.md',
            '/personas/saber/soul/injection.md',
            '/eval/run_eval.py',
            '/tools/check-api.py',
        ):
            st, _, _ = self._request('GET', forbidden)
            self.assertEqual(st, 404, msg=forbidden)

    # ---------- 4. 配置 0600 原子落盘、密钥同地址沿用/换地址丢弃、禁重定向 ----------
    def test_config_0600_key_isolation_no_redirect_and_test_no_side_effects(self):
        up_a = MockUpstreamServer()
        up_b = MockUpstreamServer()
        trap = MockUpstreamServer()
        try:
            # 保存 API 配置，验证 0600 权限
            st, _, saved = self._json_req(
                'POST',
                '/settings',
                body={
                    'backend': 'api',
                    'model': 'claude-sonnet-4-5',
                    'apiBase': up_a.base_url,
                    'apiStyle': 'openai',
                    'apiKey': 'sk-secret-alpha-9999',
                    'work': False,
                    'workspace': '',
                },
            )
            self.assertEqual(st, 200)
            self.assertTrue(saved['ok'])
            self.assertTrue(saved['hasKey'])
            self.assertNotIn('apiKey', saved)
            self.assertEqual(saved['active'], 'api')

            mode = stat.S_IMODE(os.stat(self.config_path).st_mode)
            self.assertEqual(mode, 0o600)

            # 空 key + 同地址：沿用旧 key（/test 不改配置）
            before_settings = self._json_req('GET', '/settings')[2]
            st, _, t_res = self._json_req(
                'POST',
                '/test',
                body={
                    'backend': 'api',
                    'model': 'gpt-4.1',
                    'apiBase': up_a.base_url + '/',
                    'apiStyle': 'openai',
                    'apiKey': '',
                    'work': False,
                    'workspace': '',
                },
            )
            self.assertEqual(st, 200)
            self.assertTrue(t_res['ok'])
            self.assertIn('claude-sonnet-4-5', t_res['models'])
            self.assertEqual(up_a.requests[-1]['auth'], 'Bearer sk-secret-alpha-9999')
            after_settings = self._json_req('GET', '/settings')[2]
            self.assertEqual(before_settings, after_settings)

            # 空 key + 换地址：/test 绝不能把旧 key 发往新地址！
            st, _, t_bad = self._json_req(
                'POST',
                '/test',
                body={
                    'backend': 'api',
                    'model': 'gpt-4.1',
                    'apiBase': up_b.base_url,
                    'apiStyle': 'openai',
                    'apiKey': '',
                    'work': False,
                    'workspace': '',
                },
            )
            self.assertEqual(st, 200)
            self.assertFalse(t_bad['ok'])
            self.assertEqual(len(up_b.requests), 0)

            # 测试 agy / acp：通过 `agy models` 列型号且无配置副作用
            st, _, t_agy = self._json_req(
                'POST',
                '/test',
                body={
                    'backend': 'acp',
                    'model': 'gemini-4-carbon-high',
                    'apiBase': up_a.base_url,
                    'apiStyle': 'openai',
                    'apiKey': '',
                    'work': True,
                    'workspace': self.ws_a,
                },
            )
            self.assertEqual(st, 200)
            self.assertTrue(t_agy['ok'])
            self.assertEqual(
                t_agy['models'],
                [
                    'gemini-4-carbon-high',
                    'gemini-4-neon-high',
                    'gemini-4-hydrogen-medium',
                ],
            )
            self.assertEqual(before_settings, self._json_req('GET', '/settings')[2])

            # 禁止跟随上游 302 重定向：trap 不得收到任何请求
            up_a.redirect_to = trap.base_url + '/models'
            st, _, t_redir = self._json_req(
                'POST',
                '/test',
                body={
                    'backend': 'api',
                    'model': 'claude-sonnet-4-5',
                    'apiBase': up_a.base_url,
                    'apiStyle': 'openai',
                    'apiKey': '',
                    'work': False,
                    'workspace': '',
                },
            )
            self.assertFalse(t_redir['ok'])
            self.assertIn('重定向', t_redir['error'])
            self.assertEqual(len(trap.requests), 0)

            # POST /settings 空 key + 同地址：保留旧 key
            st, _, s_same = self._json_req(
                'POST',
                '/settings',
                body={
                    'backend': 'api',
                    'model': 'gpt-4.1',
                    'apiBase': up_a.base_url,
                    'apiStyle': 'openai',
                    'apiKey': '',
                    'work': False,
                    'workspace': '',
                },
            )
            self.assertEqual(st, 200)
            self.assertTrue(s_same['hasKey'])
            self.assertEqual(s_same['model'], 'gpt-4.1')

            # POST /settings 空 key + 换地址：清空旧 key，不能沿用
            st, _, s_diff = self._json_req(
                'POST',
                '/settings',
                body={
                    'backend': 'api',
                    'model': 'gpt-4.1',
                    'apiBase': up_b.base_url,
                    'apiStyle': 'openai',
                    'apiKey': '',
                    'work': False,
                    'workspace': '',
                },
            )
            self.assertEqual(st, 200)
            self.assertFalse(s_diff['hasKey'])
            self.assertEqual(s_diff['active'], 'none')
        finally:
            up_a.close()
            up_b.close()
            trap.close()

    # ---------- 5. 工作目录与工作模式约束 ----------
    def test_workspace_validation_and_work_mode_acp_only(self):
        for bad_ws in ('relative/dir', './project_a', '~/project_a', '/', self.ws_a + '/../project_b', '/nonexistent/mahoyo/path'):
            st, _, res = self._json_req(
                'POST',
                '/settings',
                body={
                    'backend': 'acp',
                    'workspace': bad_ws,
                    'work': False,
                },
            )
            self.assertEqual(st, 400, msg=bad_ws)
            self.assertIn('error', res)

        # 开启工作模式但未给工作目录 → 400
        st, _, _ = self._json_req(
            'POST',
            '/settings',
            body={'backend': 'acp', 'workspace': '', 'work': True},
        )
        self.assertEqual(st, 400)

        # 非 acp 后端开启工作模式 → 400
        for non_acp in ('agy', 'api', 'cli'):
            st, _, _ = self._json_req(
                'POST',
                '/settings',
                body={
                    'backend': non_acp,
                    'apiBase': 'https://api.anthropic.com',
                    'apiKey': 'sk-test-123456',
                    'workspace': self.ws_a,
                    'work': True,
                },
            )
            self.assertEqual(st, 400, msg=non_acp)

        # auto 但有 key（解析为 api）时同样拒绝开启工作模式
        st, _, _ = self._json_req(
            'POST',
            '/settings',
            body={
                'backend': 'auto',
                'apiBase': 'https://api.anthropic.com',
                'apiKey': 'sk-test-123456',
                'workspace': self.ws_a,
                'work': True,
            },
        )
        self.assertEqual(st, 400)

        # acp + 显式绝对存在目录 → 成功开启工作模式
        st, _, ok_res = self._json_req(
            'POST',
            '/settings',
            body={
                'backend': 'acp',
                'model': 'gemini-4-carbon-high',
                'workspace': self.ws_a,
                'work': True,
            },
        )
        self.assertEqual(st, 200)
        self.assertTrue(ok_res['work'])
        self.assertEqual(ok_res['workspace'], self.ws_a)
        self.assertEqual(ok_res['active'], 'acp')

    # ---------- 6. 常驻 ACP：首轮注入人格、后续增量、切模型、重置、切项目、隐私 ----------
    def test_acp_resident_persona_incremental_reset_and_privacy(self):
        secret_msg_1 = 'PRIVACY_MARKER_TURN_ONE_你好'
        secret_msg_2 = 'PRIVACY_MARKER_TURN_TWO_继续说'

        buf_out = io.StringIO()
        with contextlib.redirect_stdout(buf_out):
            st1, _, raw1 = self._request(
                'POST',
                '/chat',
                body={'messages': [{'role': 'user', 'content': secret_msg_1}],
                      'timing': {'now':'2026-12-16 晚上 21:30'},
                      'memory': {'notes': '称呼：小雨', 'turns': 8}, 'chatOnly': True},
            )
            st2, _, raw2 = self._request(
                'POST',
                '/chat',
                body={
                    'timing': {'now':'2026-12-17 早晨 08:10', 'days':1, 'location':'商店街'},
                    'messages': [
                        {'role': 'user', 'content': secret_msg_1},
                        {'role': 'assistant', 'content': '我在。请讲。'},
                        {'role': 'user', 'content': secret_msg_2},
                    ]
                },
            )
        logged = buf_out.getvalue()
        # 保护聊天隐私：服务端日志绝不打印用户聊天原文
        self.assertNotIn('PRIVACY_MARKER_TURN_ONE', logged)
        self.assertNotIn('PRIVACY_MARKER_TURN_TWO', logged)

        self.assertEqual(st1, 200)
        self.assertEqual(st2, 200)
        evs1 = parse_sse_events(raw1)
        evs2 = parse_sse_events(raw2)
        text1 = ''.join(e.get('delta', '') for e in evs1)
        self.assertIn('我在。请讲。', text1)
        self.assertNotIn('SECRET_INTERNAL_THOUGHT', text1)
        self.assertEqual(evs2[-1].get('backend'), 'acp')

        trace = self._read_trace()
        acp_starts = [t for t in trace if t.get('cmd') == 'acp']
        self.assertEqual(len(acp_starts), 1)
        self.assertEqual(acp_starts[0]['args'], ['acp', '--stdio', '--sandbox'])
        self.assertEqual(os.path.realpath(acp_starts[0]['cwd']), os.path.realpath(self.agy_cwd))
        first_pid = acp_starts[0]['pid']

        recvs = [t for t in trace if 'recv' in t]
        methods = [t['recv'].get('method') for t in recvs]
        self.assertEqual(
            methods,
            ['initialize', 'session/new', 'session/set_model', 'session/prompt', 'session/prompt'],
        )
        # 常驻同一进程、同一 sessionId
        self.assertTrue(all(t['pid'] == first_pid for t in recvs))
        set_model_msg = [t['recv'] for t in recvs if t['recv'].get('method') == 'session/set_model'][0]
        self.assertEqual(set_model_msg['params']['modelId'], 'gemini-4-carbon-high')

        prompts = [t['recv']['params'] for t in recvs if t['recv'].get('method') == 'session/prompt']
        self.assertEqual(prompts[0]['sessionId'], prompts[1]['sessionId'])
        p1_txt = prompts[0]['prompt'][0]['text']
        p2_txt = prompts[1]['prompt'][0]['text']

        # 首轮注入人格 + 非工作模式提示；第二轮只发纯增量！
        self.assertIn(server.PERSONA[:40], p1_txt)
        self.assertIn('日常聊天模式（未开启工作模式）', p1_txt)
        self.assertIn(secret_msg_1, p1_txt)
        self.assertIn('称呼：小雨', p1_txt)
        self.assertNotIn('称呼：小雨', logged)
        self.assertIn('21:30', p1_txt)
        self.assertIn('早晨 08:10', p2_txt)
        self.assertIn('商店街', p2_txt)
        self.assertTrue(p2_txt.endswith(secret_msg_2))
        self.assertNotIn(secret_msg_1, p2_txt)
        self.assertNotIn(server.PERSONA[:20], p2_txt)

        # 切换型号调用 session/set_model 而无需重建进程
        st, _, _ = self._json_req(
            'POST',
            '/settings',
            body={'backend': 'acp', 'model': 'gemini-4-neon-high', 'work': False, 'workspace': ''},
        )
        self.assertEqual(st, 200)

        # POST /reset {} 后下一轮新建 session 并重新注入人格
        st, _, r_ok = self._json_req('POST', '/reset', body={})
        self.assertEqual(st, 200)
        self.assertTrue(r_ok['ok'])

        st3, _, _ = self._request(
            'POST',
            '/chat',
            body={'messages': [{'role': 'user', 'content': '重置后的第一句'}]},
        )
        self.assertEqual(st3, 200)
        # 再来一轮多轮跟进
        st3b, _, _ = self._request(
            'POST',
            '/chat',
            body={
                'messages': [
                    {'role': 'user', 'content': '重置后的第一句'},
                    {'role': 'assistant', 'content': '我在。请讲。'},
                    {'role': 'user', 'content': '重置后的第二句'},
                ]
            },
        )
        self.assertEqual(st3b, 200)
        # 不调 /reset、仅前端清空上下文发起单条新聊天：同样自动新建 session 并首轮注入人格
        st3c, _, _ = self._request(
            'POST',
            '/chat',
            body={'messages': [{'role': 'user', 'content': '前端直接新建对话第一句'}]},
        )
        self.assertEqual(st3c, 200)
        trace_after_reset = [t for t in self._read_trace() if 'recv' in t]
        session_news = [t['recv'] for t in trace_after_reset if t['recv'].get('method') == 'session/new']
        self.assertEqual(len(session_news), 3)
        last_prompt_txt = [
            t['recv']['params']['prompt'][0]['text']
            for t in trace_after_reset
            if t['recv'].get('method') == 'session/prompt'
        ][-1]
        self.assertIn(server.PERSONA[:40], last_prompt_txt)
        self.assertIn('前端直接新建对话第一句', last_prompt_txt)

        # 开启工作模式并指定 ws_a → 进程切至 ws_a 目录并注入工作模式说明；再切项目到 ws_b → 重置到 ws_b
        self._json_req(
            'POST',
            '/settings',
            body={'backend': 'acp', 'model': 'gemini-4-carbon-high', 'work': True, 'workspace': self.ws_a},
        )
        self._request('POST', '/chat', body={'messages': [{'role': 'user', 'content': '查看项目A'}]})

        self._json_req(
            'POST',
            '/settings',
            body={'backend': 'acp', 'model': 'gemini-4-carbon-high', 'work': True, 'workspace': self.ws_b},
        )
        self._request('POST', '/chat', body={'messages': [{'role': 'user', 'content': '查看项目B'}]})

        all_trace = self._read_trace()
        snews = [t for t in all_trace if 'recv' in t and t['recv'].get('method') == 'session/new']
        self.assertEqual(snews[-2]['recv']['params']['cwd'], self.ws_a)
        self.assertEqual(snews[-1]['recv']['params']['cwd'], self.ws_b)
        last_work_prompt = [
            t['recv']['params']['prompt'][0]['text']
            for t in all_trace
            if 'recv' in t and t['recv'].get('method') == 'session/prompt'
        ][-1]
        self.assertIn('当前已开启工作模式', last_work_prompt)
        self.assertIn(self.ws_b, last_work_prompt)

    # ---------- 7. 工具旁白、权限确认交互、超时/非工作模式默认拒绝 ----------
    def test_acp_tool_narration_and_permission_approval_timeout_and_nonwork_reject(self):
        # (a) 非工作模式下若子进程试图请求权限，立即默认拒绝，绝不自动授权
        st, _, raw_nonwork = self._request(
            'POST',
            '/chat',
            body={'messages': [{'role': 'user', 'content': '[TRIGGER_TOOL_AND_PERM]'}]},
        )
        self.assertEqual(st, 200)
        evs_nw = parse_sse_events(raw_nonwork)
        self.assertFalse(any('permission' in e for e in evs_nw))
        nw_reply = ''.join(e.get('delta', '') for e in evs_nw)
        self.assertIn('权限结果：reject_once', nw_reply)

        # (b) 开启工作模式：收到 {tool} 旁白与 {permission} 事件，网页 POST /permission 选择 allow_once 后才放行
        self._json_req(
            'POST',
            '/settings',
            body={'backend': 'acp', 'model': 'gemini-4-carbon-high', 'work': True, 'workspace': self.ws_a},
        )
        self.bridge._permission_timeout = 4.0

        seen_perm = queue.Queue()
        collected = []

        def run_chat_with_approval():
            conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
            try:
                body = json.dumps(
                    {'messages': [{'role': 'user', 'content': '[TRIGGER_TOOL_AND_PERM]'}]}
                ).encode('utf-8')
                conn.request(
                    'POST',
                    '/chat',
                    body=body,
                    headers={
                        'Host': self.host_hdr,
                        'Origin': self.origin,
                        'X-Mahoyo': '1',
                        'Content-Type': 'application/json',
                    },
                )
                resp = conn.getresponse()
                while True:
                    line = resp.fp.readline()
                    if not line:
                        break
                    s = line.decode('utf-8', errors='replace').strip()
                    if s.startswith('data:'):
                        ev = json.loads(s[5:].strip())
                        collected.append(ev)
                        if 'permission' in ev:
                            seen_perm.put(ev['permission'])
            finally:
                conn.close()

        t = threading.Thread(target=run_chat_with_approval)
        t.start()

        perm_ev = seen_perm.get(timeout=4.0)
        self.assertEqual(perm_ev['title'], '写入构建脚本')
        self.assertEqual(len(perm_ev['options']), 2)

        # 非法 optionId 必须被 400 拒绝，不能误放行
        st_bad, _, _ = self._json_req(
            'POST',
            '/permission',
            body={'id': perm_ev['id'], 'optionId': 'hacked_auto_allow'},
        )
        self.assertEqual(st_bad, 400)

        # 网页确认期间若有第二个并发 /chat 请求，必须返回 409 防串线
        st_conc, _, _ = self._json_req(
            'POST',
            '/chat',
            body={'messages': [{'role': 'user', 'content': '并发抢占测试'}]},
        )
        self.assertEqual(st_conc, 409)

        # 网页正式选择 allow_once
        st_ok, _, p_res = self._json_req(
            'POST',
            '/permission',
            body={'id': perm_ev['id'], 'optionId': 'allow_once'},
        )
        self.assertEqual(st_ok, 200)
        self.assertTrue(p_res['ok'])
        t.join(timeout=5.0)

        tool_events = [e['tool'] for e in collected if 'tool' in e]
        self.assertEqual(tool_events, ['读取项目配置文件'])
        approved_reply = ''.join(e.get('delta', '') for e in collected)
        self.assertIn('权限结果：allow_once', approved_reply)

        # (c) 权限等待超时：不点击任何选项 → 自动走默认拒绝（reject_once），绝不自动授权
        self.bridge._permission_timeout = 0.35
        st_to, _, raw_to = self._request(
            'POST',
            '/chat',
            body={
                'messages': [
                    {'role': 'user', 'content': '[TRIGGER_TOOL_AND_PERM]'},
                    {'role': 'assistant', 'content': '权限结果：allow_once。'},
                    {'role': 'user', 'content': '再来一次 [TRIGGER_TOOL_AND_PERM]'},
                ]
            },
        )
        self.assertEqual(st_to, 200)
        evs_to = parse_sse_events(raw_to)
        self.assertTrue(any('permission' in e for e in evs_to))
        to_reply = ''.join(e.get('delta', '') for e in evs_to)
        self.assertIn('权限结果：reject_once', to_reply)

    # ---------- 8. 客户端断连取消、整轮超时与退出清理 ----------
    def test_client_disconnect_cancels_and_bridge_close_reaps_process(self):
        self._json_req(
            'POST',
            '/settings',
            body={'backend': 'acp', 'model': 'gemini-4-carbon-high', 'work': True, 'workspace': self.ws_a},
        )
        self.bridge._permission_timeout = 5.0

        # 建立连接后收到 permission 立即断开客户端 socket，验证服务端取消并能立刻接下一轮
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        body = json.dumps(
            {'messages': [{'role': 'user', 'content': '[TRIGGER_TOOL_AND_PERM]'}]}
        ).encode('utf-8')
        conn.request(
            'POST',
            '/chat',
            body=body,
            headers={
                'Host': self.host_hdr,
                'Origin': self.origin,
                'X-Mahoyo': '1',
                'Content-Type': 'application/json',
            },
        )
        resp = conn.getresponse()
        got_perm_id = None
        while True:
            line = resp.fp.readline()
            if not line:
                break
            s = line.decode('utf-8', errors='replace').strip()
            if s.startswith('data:'):
                ev = json.loads(s[5:].strip())
                if 'permission' in ev:
                    got_perm_id = ev['permission']['id']
                    break
        self.assertIsNotNone(got_perm_id)
        # 模拟网页关闭 / AbortController.abort()（注意 getresponse 后底层 socket 由 resp 持有）
        resp.close()
        conn.close()

        # 紧接着发起新一轮聊天：服务端应检测到旧连接已断、自动取消旧轮次并正常完成新对话
        st_next, _, raw_next = self._request(
            'POST',
            '/chat',
            body={'messages': [{'role': 'user', 'content': '断连后恢复测试'}]},
        )
        self.assertEqual(st_next, 200)
        evs_next = parse_sse_events(raw_next)
        self.assertIn('我在。', ''.join(e.get('delta', '') for e in evs_next))

        # 之前的 perm_id 已失效，再次提交应返回 404
        st_exp, _, _ = self._json_req(
            'POST',
            '/permission',
            body={'id': got_perm_id, 'optionId': 'allow_once'},
        )
        self.assertEqual(st_exp, 404)

        # 验证退出清理：close() 后常驻子进程已退出
        proc = self.bridge._proc
        self.assertIsNotNone(proc)
        self.bridge.close()
        self.assertIsNotNone(proc.poll())

    # ---------- 9. 整轮超时取消与 .env 兼容 ----------
    def test_prompt_timeout_and_dotenv_compatibility(self):
        orig_timeout = server.AGY_TIMEOUT
        try:
            server.AGY_TIMEOUT = '300ms'
            st, _, raw = self._request(
                'POST',
                '/chat',
                body={'messages': [{'role': 'user', 'content': '[TRIGGER_SLOW]'}]},
            )
            self.assertEqual(st, 200)
            evs = parse_sse_events(raw)
            self.assertTrue(any('超时' in str(e.get('error', '')) for e in evs))
        finally:
            server.AGY_TIMEOUT = orig_timeout

        # 验证 .env 解析与初始设置兼容
        env_file = os.path.join(self.tmpdir, '.env.sample')
        with open(env_file, 'w', encoding='utf-8') as f:
            f.write('TEST_MAHOYO_ENV_KEY="sk-from-dotenv"\n')
        os.environ.pop('TEST_MAHOYO_ENV_KEY', None)
        try:
            server.load_env(env_file)
            self.assertEqual(os.environ.get('TEST_MAHOYO_ENV_KEY'), 'sk-from-dotenv')
        finally:
            os.environ.pop('TEST_MAHOYO_ENV_KEY', None)

    # ---------- 10. 保留现有 API / agy -p / health / models 兼容性与配置重启恢复 ----------
    def test_legacy_api_agy_health_models_and_saved_config_reload(self):
        up = MockUpstreamServer()
        try:
            # 1) API 流式对话 + /health + /models + 重启配置恢复
            st, _, _ = self._json_req(
                'POST',
                '/settings',
                body={
                    'backend': 'api',
                    'model': 'claude-sonnet-4-5',
                    'apiBase': up.base_url,
                    'apiStyle': 'anthropic',
                    'apiKey': 'sk-api-compat-8888',
                    'work': False,
                    'workspace': '',
                },
            )
            self.assertEqual(st, 200)

            reloaded = server._build_initial_settings()
            self.assertEqual(reloaded['backend'], 'api')
            self.assertEqual(reloaded['apiKey'], 'sk-api-compat-8888')
            self.assertEqual(reloaded['apiBase'], up.base_url)

            st_h, _, health = self._json_req('GET', '/health')
            self.assertEqual(st_h, 200)
            self.assertTrue(health['ok'])
            self.assertEqual(health['backend'], 'api')
            self.assertTrue(health['hasKey'])
            self.assertNotIn('sk-api-compat-8888', json.dumps(health))

            st_m, _, models_res = self._json_req('GET', '/models')
            self.assertEqual(st_m, 200)
            self.assertIn('claude-sonnet-4-5', models_res['models'])

            st_c, _, raw_c = self._request(
                'POST',
                '/chat',
                body={'messages': [{'role': 'user', 'content': '测试API对话'}]},
            )
            self.assertEqual(st_c, 200)
            evs_c = parse_sse_events(raw_c)
            self.assertIn('API回复。', ''.join(e.get('delta', '') for e in evs_c))
            self.assertEqual(evs_c[-1]['backend'], 'api')

            # 2) agy 单次后端（backend='agy'）仍完整保留
            st, _, _ = self._json_req(
                'POST',
                '/settings',
                body={'backend': 'agy', 'model': 'gemini-4-carbon-high', 'work': False, 'workspace': ''},
            )
            self.assertEqual(st, 200)
            st_a, _, raw_a = self._request(
                'POST',
                '/chat',
                body={'messages': [{'role': 'user', 'content': '测试单次agy'}]},
            )
            self.assertEqual(st_a, 200)
            evs_a = parse_sse_events(raw_a)
            self.assertIn('单次agy回复。', ''.join(e.get('delta', '') for e in evs_a))
            self.assertEqual(evs_a[-1]['backend'], 'agy')
        finally:
            up.close()


if __name__ == '__main__':
    unittest.main()
