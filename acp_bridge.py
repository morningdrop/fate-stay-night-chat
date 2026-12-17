#!/usr/bin/env python3
"""
Fate/stay night 模拟对话网页 · 常驻 ACP（Agent Client Protocol）客户端桥接（纯 Python 3.9 标准库）
-------------------------------------------------------------------------
通过 `agy acp --stdio --sandbox` 建立常驻 JSON-RPC 2.0（NDJSON over stdio）连接：
  - initialize
  - session/new
  - session/set_model
  - session/prompt / session/cancel
  - session/update（agent_message_chunk 流式文本、tool_call / tool_call_update 工具旁白）
  - session/request_permission（同步等待前端选择；超时、断连、取消、重置一律默认拒绝，绝不自动授权）
"""

import hashlib
import json
import os
import queue
import re
import secrets
import signal
import subprocess
import threading
import time

MAX_CONTEXT_TURNS = 16

KIND_LABELS = {
    'read': '读取文件',
    'edit': '修改文件',
    'delete': '删除文件',
    'move': '移动文件',
    'search': '检索内容',
    'execute': '执行命令',
    'think': '思考分析',
    'fetch': '获取资源',
    'switch_mode': '切换模式',
}


class AcpError(RuntimeError):
    """ACP 协议或子进程错误"""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class AcpCancelledError(AcpError):
    """当前对话轮次已被客户端取消或重置"""


class AcpTimeoutError(AcpError):
    """ACP 请求或对话轮次超时"""


def parse_timeout_seconds(raw, default=180.0):
    if raw is None:
        return float(default)
    if isinstance(raw, (int, float)):
        return float(raw) if raw > 0 else float(default)
    s = str(raw).strip().lower()
    if not s:
        return float(default)
    m = re.match(r'^(\d+(?:\.\d+)?)\s*(ms|s|m|h)?$', s)
    if not m:
        return float(default)
    val = float(m.group(1))
    unit = m.group(2) or 's'
    if unit == 'ms':
        val = val / 1000.0
    elif unit == 'm':
        val = val * 60.0
    elif unit == 'h':
        val = val * 3600.0
    return val if val > 0 else float(default)


def _clean_single_line(text, limit=160):
    s = re.sub(r'[\r\n\t\x00-\x1f]+', ' ', str(text or '')).strip()
    s = re.sub(r'\s{2,}', ' ', s)
    if len(s) > limit:
        return s[: limit - 1] + '…'
    return s


def extract_text_from_update(upd):
    """仅提取 agent_message_chunk 的对话文本，绝不混入思考流或用户回显"""
    if not isinstance(upd, dict):
        return ''
    kind = upd.get('sessionUpdate') or upd.get('type')
    if kind != 'agent_message_chunk':
        return ''
    content = upd.get('content')
    if isinstance(content, dict):
        ctype = content.get('type')
        if ctype in (None, 'text') and isinstance(content.get('text'), str):
            return content['text']
        return ''
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get('type') in (None, 'text'):
                t = item.get('text')
                if isinstance(t, str) and t:
                    parts.append(t)
        return ''.join(parts)
    if isinstance(content, str):
        return content
    if isinstance(upd.get('text'), str):
        return upd['text']
    return ''


def extract_tool_narration(upd, tool_cache):
    """从 tool_call / tool_call_update 提取精炼且去重的工具旁白"""
    if not isinstance(upd, dict):
        return None
    kind = upd.get('sessionUpdate') or upd.get('type')
    if kind not in ('tool_call', 'tool_call_update'):
        return None

    tool_id = str(upd.get('toolCallId') or upd.get('id') or '').strip()
    raw_title = (
        upd.get('title')
        or upd.get('name')
        or upd.get('toolName')
        or ''
    )
    title = _clean_single_line(raw_title, 160)
    tool_kind = str(upd.get('kind') or '').strip().lower()
    status = str(upd.get('status') or '').strip().lower()

    prev = tool_cache.get(tool_id) if tool_id else None
    if not title:
        if prev and prev.get('title'):
            title = prev['title']
        elif tool_kind in KIND_LABELS:
            title = KIND_LABELS[tool_kind]
        elif kind == 'tool_call':
            title = '调用工具'
        else:
            return None

    if kind == 'tool_call' or prev is None:
        if tool_id:
            tool_cache[tool_id] = {'title': title, 'status': status}
        return title

    # tool_call_update：仅在标题变具体或状态变为失败时发新旁白，避免重复刷屏
    prev_title = prev.get('title') or ''
    prev_status = prev.get('status') or ''
    changed_title = bool(raw_title and title != prev_title)
    if changed_title:
        prev['title'] = title
    if status:
        prev['status'] = status

    if status == 'failed' and prev_status != 'failed':
        return '{}（失败）'.format(prev['title'])
    if changed_title:
        return title
    return None


def normalize_permission_options(raw_options):
    out = []
    seen = set()
    if not isinstance(raw_options, list):
        return out
    for item in raw_options:
        if not isinstance(item, dict):
            continue
        opt_id = str(item.get('optionId') if item.get('optionId') is not None else '').strip()
        if not opt_id or opt_id in seen:
            continue
        seen.add(opt_id)
        name = _clean_single_line(item.get('name') or opt_id, 80)
        kind = _clean_single_line(item.get('kind') or 'other', 40)
        out.append({'optionId': opt_id, 'name': name, 'kind': kind})
    return out


def pick_reject_option_id(options):
    """
    在默认拒绝场景下挑选明确的拒绝选项（如 reject_once），
    绝不挑选任何含 allow 的选项；若无拒绝选项则返回 None 以便回退为 cancelled。
    """
    if not isinstance(options, list):
        return None

    def _is_safe_non_allow(opt):
        k = str(opt.get('kind') or '').lower()
        oid = str(opt.get('optionId') or '').lower()
        nm = str(opt.get('name') or '').lower()
        return ('allow' not in k) and ('allow' not in oid) and ('允许' not in nm)

    for opt in options:
        if not isinstance(opt, dict) or not _is_safe_non_allow(opt):
            continue
        if str(opt.get('kind') or '').lower() == 'reject_once':
            return opt.get('optionId')

    for opt in options:
        if not isinstance(opt, dict) or not _is_safe_non_allow(opt):
            continue
        k = str(opt.get('kind') or '').lower()
        if k.startswith('reject') or 'deny' in k or 'reject' in k:
            return opt.get('optionId')

    for opt in options:
        if not isinstance(opt, dict) or not _is_safe_non_allow(opt):
            continue
        oid = str(opt.get('optionId') or '').lower()
        if oid.startswith('reject') or oid.startswith('deny') or oid == 'cancel':
            return opt.get('optionId')

    return None


def extract_available_models(session_result):
    if not isinstance(session_result, dict):
        return []
    models_obj = session_result.get('models')
    candidates = []
    if isinstance(models_obj, dict):
        candidates = models_obj.get('availableModels') or models_obj.get('models') or []
    elif isinstance(models_obj, list):
        candidates = models_obj
    elif isinstance(session_result.get('availableModels'), list):
        candidates = session_result.get('availableModels')

    out = []
    seen = set()
    for item in candidates:
        mid = None
        if isinstance(item, str):
            mid = item.strip()
        elif isinstance(item, dict):
            raw = item.get('modelId') or item.get('id') or item.get('model') or item.get('name')
            if raw is not None:
                mid = str(raw).strip()
        if mid and mid not in seen:
            seen.add(mid)
            out.append(mid)
    return out


def build_mode_instruction(work, workspace):
    if work and workspace:
        return (
            '【当前运行状态：工作模式】\n'
            '当前已开启工作模式，当前工作目录为：{}\n'
            '你可以根据用户委托按需使用工具（在工作目录内读写文件、检索代码、执行命令等）协助完成任务，'
            '并严格遵守上述设定中的「五、工作模式」与全部角色对话规范：'
            '写入代码、命令、注释与技术文件须干净专业、不带角色腔；'
            '对话框回复保持简短纯文本角色口吻（禁 Markdown、不贴大段代码或长日志），'
            '且在回复最后单独一行附上 [[expr:...]] 表情标记。'.format(workspace)
        )
    return (
        '【当前运行状态：日常聊天模式（未开启工作模式）】\n'
        '你现在只是在日常聊天：不要调用任何工具、不要读写任何文件、不要执行任何命令，直接用角色口吻回复。'
        '若用户要求读写项目文件、修改代码或执行终端命令，请以角色口吻简短说明当前未开启工作模式，'
        '需先在连接设置中开启工作模式并指定工作目录。回复最后仍须单独一行附上 [[expr:...]] 表情标记。'
    )


def build_first_turn_prompt(messages, persona_text, work=False, workspace=''):
    """首轮注入完整人格与当前工作状态；若切换模式前已有历史对话，一并作为背景带入"""
    parts = [
        str(persona_text or '').strip(),
        build_mode_instruction(work=bool(work), workspace=workspace),
    ]
    if messages and messages[-1]['role'] == 'user':
        history = messages[:-1]
        last_user = messages[-1]['content']
    else:
        history = messages or []
        last_user = ''

    if history:
        hist_lines = ['以下为此前已进行的对话上下文：']
        for m in history:
            speaker = '你（用户）' if m.get('role') == 'user' else 'Saber'
            hist_lines.append('{}：{}'.format(speaker, m.get('content', '')))
        parts.append('\n'.join(hist_lines))

    if last_user:
        if history:
            parts.append('当前用户新消息：\n{}'.format(last_user))
        else:
            parts.append('你（用户）：{}'.format(last_user))
    return '\n\n'.join(p for p in parts if p)


class PendingPermission:
    def __init__(
        self,
        perm_id,
        rpc_id,
        session_id,
        turn_id,
        title,
        options,
        tool_call_id='',
        has_explicit_title=False,
    ):
        self.perm_id = perm_id
        self.rpc_id = rpc_id
        self.session_id = session_id
        self.turn_id = turn_id
        self.title = title
        self.options = options
        self.tool_call_id = tool_call_id
        self.has_explicit_title = bool(has_explicit_title)
        self.valid_option_ids = set(o['optionId'] for o in options)
        self.event = threading.Event()
        self.resolved = False
        self.outcome = None


class _ActiveTurn:
    def __init__(self, turn_id, session_id, prompt_rpc_id, stop_event):
        self.turn_id = turn_id
        self.session_id = session_id
        self.prompt_rpc_id = prompt_rpc_id
        self.stop_event = stop_event
        self.queue = queue.Queue()
        self.cancel_sent = False


class AcpBridge:
    """常驻 `agy acp --stdio --sandbox` JSON-RPC 客户端"""

    def __init__(
        self,
        agy_path_getter,
        default_cwd,
        init_timeout=30.0,
        prompt_timeout=180.0,
        permission_timeout=120.0,
        cancel_grace=2.0,
        cmd_builder=None,
    ):
        self._agy_path_getter = agy_path_getter
        self._default_cwd = os.path.abspath(default_cwd)
        self._init_timeout = float(init_timeout)
        self._prompt_timeout = float(prompt_timeout)
        self._permission_timeout = float(permission_timeout)
        self._cancel_grace = float(cancel_grace)
        self._cmd_builder = cmd_builder or (lambda p: [p, 'acp', '--stdio', '--sandbox'])

        self._turn_lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._state_lock = threading.Lock()

        self._proc = None
        self._proc_cwd = None
        self._stderr_tail = []

        self._next_rpc_id = 0
        self._next_turn_id = 0
        self._rpc_waiters = {}
        self._pending_permissions = {}
        self._active_turn = None

        self._session_id = None
        self._session_cwd = None
        self._session_model = None
        self._session_work = None
        self._turn_count = 0
        self._first_user_hash = None
        self._last_msg_count = 0
        self._available_models = []
        self._closed = False

    def get_available_models(self):
        with self._state_lock:
            return list(self._available_models)

    def get_turn_count(self):
        with self._state_lock:
            return self._turn_count

    def get_session_id(self):
        with self._state_lock:
            return self._session_id

    def _alloc_rpc_id(self):
        with self._state_lock:
            self._next_rpc_id += 1
            return self._next_rpc_id

    def _send_jsonrpc(self, proc, payload):
        if proc is None or proc.stdin is None:
            raise AcpError('ACP 进程未就绪')
        raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
        # 严守 ACP NDJSON 规范：单条消息不得含未转义换行符
        raw = raw.replace('\u2028', '\\u2028').replace('\u2029', '\\u2029')
        data = (raw + '\n').encode('utf-8')
        with self._io_lock:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as e:
                raise AcpError('ACP 管道写入失败：{}'.format(e))

    def _reply_rpc_result(self, proc, rpc_id, result):
        try:
            self._send_jsonrpc(proc, {'jsonrpc': '2.0', 'id': rpc_id, 'result': result})
        except AcpError:
            pass

    def _reply_rpc_error(self, proc, rpc_id, code, message):
        try:
            self._send_jsonrpc(
                proc,
                {
                    'jsonrpc': '2.0',
                    'id': rpc_id,
                    'error': {'code': int(code), 'message': str(message)},
                },
            )
        except AcpError:
            pass

    def _call_rpc(self, proc, method, params, timeout):
        rpc_id = self._alloc_rpc_id()
        waiter = queue.Queue(maxsize=1)
        with self._state_lock:
            if proc.poll() is not None:
                raise AcpError('ACP 进程已退出')
            self._rpc_waiters[rpc_id] = waiter
        try:
            self._send_jsonrpc(
                proc,
                {
                    'jsonrpc': '2.0',
                    'id': rpc_id,
                    'method': method,
                    'params': params,
                },
            )
            try:
                resp = waiter.get(timeout=timeout)
            except queue.Empty:
                raise AcpTimeoutError('ACP 调用 {} 超时'.format(method))
            if resp is None:
                raise AcpError('ACP 进程在等待 {} 响应时意外退出{}'.format(method, self._format_stderr()))
            if 'error' in resp and resp['error'] is not None:
                err = resp['error']
                if isinstance(err, dict):
                    msg = err.get('message') or json.dumps(err, ensure_ascii=False)
                    code = err.get('code')
                else:
                    msg = str(err)
                    code = None
                raise AcpError('ACP {} 错误：{}'.format(method, str(msg)[:260]), code=code)
            res = resp.get('result')
            return res if isinstance(res, dict) else ({} if res is None else {'value': res})
        finally:
            with self._state_lock:
                self._rpc_waiters.pop(rpc_id, None)

    def _format_stderr(self):
        with self._state_lock:
            if not self._stderr_tail:
                return ''
            txt = ''.join(self._stderr_tail).strip()
        if not txt:
            return ''
        return '：' + _clean_single_line(txt, 200)

    def _stderr_loop(self, proc):
        try:
            while True:
                chunk = proc.stderr.readline()
                if not chunk:
                    break
                s = chunk.decode('utf-8', errors='replace')
                with self._state_lock:
                    if proc is self._proc:
                        self._stderr_tail.append(s)
                        if len(self._stderr_tail) > 12:
                            self._stderr_tail = self._stderr_tail[-12:]
        except Exception:
            pass

    def _reader_loop(self, proc):
        try:
            while True:
                raw_line = proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode('utf-8', errors='replace').strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue

                has_id = 'id' in msg and msg.get('id') is not None
                has_method = isinstance(msg.get('method'), str) and bool(msg.get('method'))

                # 1. 客户端发出请求的响应
                if has_id and not has_method:
                    rpc_id = msg['id']
                    waiter = None
                    active_turn = None
                    with self._state_lock:
                        waiter = self._rpc_waiters.get(rpc_id)
                        if (
                            self._active_turn is not None
                            and self._active_turn.prompt_rpc_id == rpc_id
                        ):
                            active_turn = self._active_turn
                    if waiter is not None:
                        try:
                            waiter.put_nowait(msg)
                        except queue.Full:
                            pass
                    if active_turn is not None:
                        active_turn.queue.put(('prompt_done', msg))
                    continue

                # 2. 服务端通知（如 session/update）
                if has_method and not has_id:
                    method = msg['method']
                    params = msg.get('params') if isinstance(msg.get('params'), dict) else {}
                    if method == 'session/update':
                        active_turn = None
                        with self._state_lock:
                            t = self._active_turn
                            if t is not None:
                                sid = params.get('sessionId')
                                if sid in (None, '', t.session_id):
                                    active_turn = t
                        if active_turn is not None:
                            active_turn.queue.put(('update', params))
                    continue

                # 3. 服务端反向请求（如 session/request_permission）
                if has_method and has_id:
                    rpc_id = msg['id']
                    method = msg['method']
                    params = msg.get('params') if isinstance(msg.get('params'), dict) else {}
                    if method == 'session/request_permission':
                        self._on_incoming_permission_request(proc, rpc_id, params)
                    else:
                        self._reply_rpc_error(proc, rpc_id, -32601, 'Method not found')
        except Exception:
            pass
        finally:
            # EOF：唤醒所有同步等待方，绝不悬挂阻塞
            waiters = []
            perms = []
            active_turn = None
            with self._state_lock:
                if proc is self._proc:
                    waiters = list(self._rpc_waiters.values())
                    self._rpc_waiters.clear()
                    perms = list(self._pending_permissions.values())
                    self._pending_permissions.clear()
                    active_turn = self._active_turn
            for w in waiters:
                try:
                    w.put_nowait(None)
                except queue.Full:
                    pass
            for p in perms:
                if not p.resolved:
                    p.outcome = {'outcome': 'cancelled'}
                    p.resolved = True
                    p.event.set()
            if active_turn is not None:
                active_turn.queue.put(('eof', None))

    def _on_incoming_permission_request(self, proc, rpc_id, params):
        options = normalize_permission_options(params.get('options'))
        tool_call = params.get('toolCall') if isinstance(params.get('toolCall'), dict) else {}
        tool_call_id = str(tool_call.get('toolCallId') or tool_call.get('id') or '').strip()
        explicit_raw = tool_call.get('title') or params.get('title') or tool_call.get('name')
        raw_title = (
            explicit_raw
            or KIND_LABELS.get(str(tool_call.get('kind') or '').lower())
            or '请求执行工具操作'
        )
        title = _clean_single_line(raw_title, 160) or '请求执行工具操作'
        has_explicit_title = bool(_clean_single_line(explicit_raw or '', 160))

        perm = None
        active_turn = None
        with self._state_lock:
            t = self._active_turn
            sid = params.get('sessionId')
            if (
                t is not None
                and proc is self._proc
                and not t.stop_event.is_set()
                and sid in (None, '', t.session_id)
            ):
                perm_id = 'perm_' + secrets.token_hex(8)
                perm = PendingPermission(
                    perm_id=perm_id,
                    rpc_id=rpc_id,
                    session_id=t.session_id,
                    turn_id=t.turn_id,
                    title=title,
                    options=options,
                    tool_call_id=tool_call_id,
                    has_explicit_title=has_explicit_title,
                )
                self._pending_permissions[perm_id] = perm
                active_turn = t

        if perm is None or active_turn is None:
            # 无活跃轮次、会话不匹配或正在取消：一律默认拒绝
            self._reply_rpc_result(proc, rpc_id, {'outcome': {'outcome': 'cancelled'}})
            return

        active_turn.queue.put(('permission', perm))

    def resolve_permission(self, perm_id, option_id):
        """
        处理前端 POST /permission {id, optionId}。
        返回 ('ok', None) | ('not_found', err) | ('invalid', err)
        """
        pid = str(perm_id or '').strip()
        oid = '' if option_id is None else str(option_id).strip()
        if not pid:
            return 'invalid', '缺少权限请求 id'

        with self._state_lock:
            perm = self._pending_permissions.get(pid)
            if perm is None or perm.resolved:
                return 'not_found', '权限请求不存在或已过期'

            if oid in perm.valid_option_ids:
                perm.outcome = {'outcome': 'selected', 'optionId': oid}
                perm.resolved = True
                self._pending_permissions.pop(pid, None)
                perm.event.set()
                return 'ok', None

            if oid.lower() in ('', 'reject', 'cancel', 'cancelled', 'deny'):
                rej_id = pick_reject_option_id(perm.options)
                if rej_id:
                    perm.outcome = {'outcome': 'selected', 'optionId': rej_id}
                else:
                    perm.outcome = {'outcome': 'cancelled'}
                perm.resolved = True
                self._pending_permissions.pop(pid, None)
                perm.event.set()
                return 'ok', None

            return 'invalid', '无效的 optionId'

    def _reject_turn_permissions(self, proc, turn_id, cancel_turn=True):
        to_reply = []
        with self._state_lock:
            for pid in list(self._pending_permissions.keys()):
                p = self._pending_permissions[pid]
                if turn_id is None or p.turn_id == turn_id:
                    self._pending_permissions.pop(pid, None)
                    if not p.resolved:
                        if cancel_turn:
                            outcome = {'outcome': 'cancelled'}
                        else:
                            rej_id = pick_reject_option_id(p.options)
                            outcome = (
                                {'outcome': 'selected', 'optionId': rej_id}
                                if rej_id
                                else {'outcome': 'cancelled'}
                            )
                        p.outcome = outcome
                        p.resolved = True
                        p.event.set()
                        to_reply.append((p.rpc_id, outcome))
        for rpc_id, outcome in to_reply:
            self._reply_rpc_result(proc, rpc_id, {'outcome': outcome})

    def _terminate_proc_instance(self, proc):
        if proc is None:
            return
        try:
            if proc.stdin:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except Exception:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    try:
                        proc.wait(timeout=1.5)
                    except Exception:
                        pass
        finally:
            for pipe in (proc.stdout, proc.stderr):
                if pipe:
                    try:
                        pipe.close()
                    except Exception:
                        pass

    def _drop_process_locked(self):
        proc = self._proc
        self._proc = None
        self._proc_cwd = None
        self._session_id = None
        self._session_cwd = None
        self._session_model = None
        self._session_work = None
        self._turn_count = 0
        self._first_user_hash = None
        self._last_msg_count = 0
        return proc

    def _ensure_process(self, target_cwd):
        with self._state_lock:
            if self._closed:
                raise AcpError('ACP 客户端已关闭')
            if (
                self._proc is not None
                and self._proc.poll() is None
                and self._proc_cwd == target_cwd
            ):
                return self._proc
            old_proc = self._drop_process_locked()
            self._stderr_tail = []

        if old_proc is not None:
            self._terminate_proc_instance(old_proc)

        agy_path = self._agy_path_getter()
        if not agy_path:
            raise AcpError('未检测到 agy 命令')

        if target_cwd == self._default_cwd:
            os.makedirs(target_cwd, exist_ok=True)
        elif not os.path.isdir(target_cwd):
            raise AcpError('工作目录不存在或无效：{}'.format(target_cwd))

        cmd = self._cmd_builder(agy_path)
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=target_cwd,
                env={k: v for k, v in os.environ.items() if k not in (
                    'API_KEY', 'ANTHROPIC_API_KEY', 'OPENAI_API_KEY', 'ANTHROPIC_AUTH_TOKEN'
                )},
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as e:
            raise AcpError('启动 agy acp 失败：{}'.format(e))

        with self._state_lock:
            if self._closed:
                self._terminate_proc_instance(proc)
                raise AcpError('ACP 客户端已关闭')
            self._proc = proc
            self._proc_cwd = target_cwd

        t_out = threading.Thread(target=self._reader_loop, args=(proc,), daemon=True)
        t_err = threading.Thread(target=self._stderr_loop, args=(proc,), daemon=True)
        t_out.start()
        t_err.start()

        try:
            self._call_rpc(
                proc,
                'initialize',
                {
                    'protocolVersion': 1,
                    'clientCapabilities': {},
                    'clientInfo': {'name': 'mahoyo-desktop', 'version': '1.0.0'},
                },
                timeout=self._init_timeout,
            )
        except Exception:
            with self._state_lock:
                if self._proc is proc:
                    self._drop_process_locked()
            self._terminate_proc_instance(proc)
            raise

        return proc

    def _ensure_session(self, target_cwd, target_model, work):
        proc = self._ensure_process(target_cwd)
        need_new = False
        with self._state_lock:
            if (
                not self._session_id
                or self._session_cwd != target_cwd
                or self._session_work != bool(work)
            ):
                need_new = True

        if need_new:
            res = self._call_rpc(
                proc,
                'session/new',
                {'cwd': target_cwd, 'mcpServers': []},
                timeout=self._init_timeout,
            )
            sid = str(res.get('sessionId') or '').strip()
            if not sid:
                raise AcpError('ACP session/new 未返回 sessionId')
            discovered = extract_available_models(res)
            cur_model = None
            models_field = res.get('models')
            if isinstance(models_field, dict) and models_field.get('currentModelId'):
                cur_model = str(models_field['currentModelId']).strip()

            with self._state_lock:
                self._session_id = sid
                self._session_cwd = target_cwd
                self._session_work = bool(work)
                # 新建会话后一律显式调一次 session/set_model 以确保指定型号生效
                self._session_model = None
                self._turn_count = 0
                self._first_user_hash = None
                self._last_msg_count = 0
                if discovered:
                    self._available_models = discovered
            if cur_model and not target_model:
                with self._state_lock:
                    self._session_model = cur_model

        with self._state_lock:
            sid = self._session_id
            cur_set_model = self._session_model

        if target_model and cur_set_model != target_model:
            self._call_rpc(
                proc,
                'session/set_model',
                {'sessionId': sid, 'modelId': target_model},
                timeout=self._init_timeout,
            )
            with self._state_lock:
                self._session_model = target_model

        return proc, sid

    def set_model(self, model_id):
        """在现有会话上切换型号（无会话时仅忽略，待首轮创建时应用）"""
        target_model = str(model_id or '').strip()
        if not target_model:
            return
        if not self._turn_lock.acquire(timeout=2.0):
            return
        try:
            with self._state_lock:
                proc = self._proc
                sid = self._session_id
                cur = self._session_model
            if proc is not None and proc.poll() is None and sid and cur != target_model:
                self._call_rpc(
                    proc,
                    'session/set_model',
                    {'sessionId': sid, 'modelId': target_model},
                    timeout=self._init_timeout,
                )
                with self._state_lock:
                    self._session_model = target_model
        finally:
            self._turn_lock.release()

    def _send_cancel_once(self, proc, active_turn):
        should_send = False
        with self._state_lock:
            if not active_turn.cancel_sent:
                active_turn.cancel_sent = True
                should_send = True
        if should_send and proc is not None:
            try:
                self._send_jsonrpc(
                    proc,
                    {
                        'jsonrpc': '2.0',
                        'method': 'session/cancel',
                        'params': {'sessionId': active_turn.session_id},
                    },
                )
            except AcpError:
                pass

    def cancel_active(self):
        """异步触发当前活跃轮次取消与权限默认拒绝"""
        with self._state_lock:
            t = self._active_turn
            proc = self._proc
        if t is not None:
            t.stop_event.set()
            if proc is not None:
                self._reject_turn_permissions(proc, t.turn_id, cancel_turn=True)
                self._send_cancel_once(proc, t)
            t.queue.put(('cancel', None))

    def reset(self, restart_process=False):
        """新聊天或切换项目/工作模式时重置会话"""
        self.cancel_active()
        with self._turn_lock:
            old_proc = None
            with self._state_lock:
                if restart_process:
                    old_proc = self._drop_process_locked()
                else:
                    self._session_id = None
                    self._session_cwd = None
                    self._session_model = None
                    self._session_work = None
                    self._turn_count = 0
                    self._first_user_hash = None
                    self._last_msg_count = 0
            if old_proc is not None:
                self._terminate_proc_instance(old_proc)

    def close(self):
        """服务退出或切离 ACP 后端时彻底清理子进程与挂起状态"""
        with self._state_lock:
            self._closed = True
        self.cancel_active()
        old_proc = None
        with self._state_lock:
            old_proc = self._drop_process_locked()
            perms = list(self._pending_permissions.values())
            self._pending_permissions.clear()
        for p in perms:
            if not p.resolved:
                p.outcome = {'outcome': 'cancelled'}
                p.resolved = True
                p.event.set()
        if old_proc is not None:
            self._terminate_proc_instance(old_proc)

    def reopen(self):
        with self._state_lock:
            self._closed = False

    def _abort_turn_and_drain(self, proc, active_turn, was_first_turn):
        self._reject_turn_permissions(proc, active_turn.turn_id, cancel_turn=True)
        self._send_cancel_once(proc, active_turn)

        grace_deadline = time.monotonic() + self._cancel_grace
        cleanly_cancelled = False
        while time.monotonic() < grace_deadline:
            rem = max(0.02, min(0.2, grace_deadline - time.monotonic()))
            try:
                ev_type, _ = active_turn.queue.get(timeout=rem)
            except queue.Empty:
                continue
            if ev_type == 'prompt_done':
                cleanly_cancelled = True
                break
            if ev_type == 'eof':
                break

        if not cleanly_cancelled:
            dead_proc = None
            with self._state_lock:
                if self._proc is proc:
                    dead_proc = self._drop_process_locked()
            if dead_proc is not None:
                self._terminate_proc_instance(dead_proc)
        elif was_first_turn:
            # 首轮注入人格时尚未完成即被取消，作废该会话以确保下次首轮完整注入人格
            with self._state_lock:
                if self._session_id == active_turn.session_id and self._turn_count == 0:
                    self._session_id = None
                    self._session_model = None

    def prompt(
        self,
        messages,
        persona_text,
        work,
        workspace,
        model,
        on_delta,
        on_tool=None,
        on_permission=None,
        stop_event=None,
        is_disconnected=None,
        timeout=None,
        raw_message_count=None,
        chat_background='',
        turn_context='',
    ):
        """
        执行一轮 ACP 对话：
          - 首轮注入人格与当前工作模式说明；
          - 同一会话后续轮次仅发送用户增量消息；
          - 若检测到前端清空了上下文（新聊天）或切换工作目录/模式，自动新建会话。
        """
        if not messages:
            raise AcpError('消息列表为空')

        if stop_event is None:
            stop_event = threading.Event()

        self.reopen()

        if not self._turn_lock.acquire(timeout=2.5):
            raise AcpError('上一轮 ACP 对话正在收尾，请稍后重试')

        try:
            use_work = bool(work)
            if use_work:
                if not workspace or not os.path.isabs(workspace) or not os.path.isdir(workspace):
                    raise AcpError('工作模式需要有效的显式绝对工作目录')
                target_cwd = workspace
            else:
                target_cwd = self._default_cwd

            first_hash = hashlib.sha256(
                messages[0].get('content', '').encode('utf-8')
            ).hexdigest()
            check_count = raw_message_count if raw_message_count is not None else len(messages)

            with self._state_lock:
                if self._turn_count > 0:
                    is_implicit_reset = False
                    if check_count <= 1:
                        is_implicit_reset = True
                    elif (
                        len(messages) < MAX_CONTEXT_TURNS
                        and self._last_msg_count < MAX_CONTEXT_TURNS
                        and self._first_user_hash
                        and first_hash != self._first_user_hash
                    ):
                        is_implicit_reset = True
                    elif check_count + 1 < self._last_msg_count:
                        is_implicit_reset = True

                    if is_implicit_reset:
                        self._session_id = None
                        self._session_model = None
                        self._turn_count = 0
                        self._first_user_hash = None
                        self._last_msg_count = 0

            proc, sid = self._ensure_session(target_cwd, str(model or '').strip(), use_work)

            with self._state_lock:
                was_first_turn = self._turn_count == 0
                self._next_turn_id += 1
                turn_id = self._next_turn_id

            if turn_context:
                messages = list(messages)
                messages[-1] = dict(messages[-1], content=turn_context + messages[-1]['content'])
            if was_first_turn:
                if chat_background:
                    messages = list(messages)
                    messages[-1] = dict(messages[-1], content=chat_background + messages[-1]['content'])
                prompt_text = build_first_turn_prompt(
                    messages,
                    persona_text=persona_text,
                    work=use_work,
                    workspace=target_cwd if use_work else '',
                )
            else:
                prompt_text = messages[-1].get('content', '')

            prompt_rpc_id = self._alloc_rpc_id()
            active_turn = _ActiveTurn(
                turn_id=turn_id,
                session_id=sid,
                prompt_rpc_id=prompt_rpc_id,
                stop_event=stop_event,
            )
            with self._state_lock:
                self._active_turn = active_turn

            turn_timeout = float(timeout) if timeout and timeout > 0 else self._prompt_timeout
            deadline = time.monotonic() + turn_timeout
            tool_cache = {}
            got_delta = False
            got_tool = False

            turn_finished = False
            aborted = False
            prompt_sent = False

            try:
                self._send_jsonrpc(
                    proc,
                    {
                        'jsonrpc': '2.0',
                        'id': prompt_rpc_id,
                        'method': 'session/prompt',
                        'params': {
                            'sessionId': sid,
                            'prompt': [{'type': 'text', 'text': prompt_text}],
                        },
                    },
                )
                prompt_sent = True

                while True:
                    if stop_event.is_set() or (is_disconnected and is_disconnected()):
                        stop_event.set()
                        aborted = True
                        self._abort_turn_and_drain(proc, active_turn, was_first_turn)
                        raise AcpCancelledError('客户端已断开或取消')

                    now = time.monotonic()
                    if now >= deadline:
                        aborted = True
                        self._abort_turn_and_drain(proc, active_turn, was_first_turn)
                        raise AcpTimeoutError('ACP 对话超时')

                    slice_wait = min(0.2, max(0.02, deadline - now))
                    try:
                        ev_type, payload = active_turn.queue.get(timeout=slice_wait)
                    except queue.Empty:
                        continue

                    if ev_type == 'cancel':
                        stop_event.set()
                        aborted = True
                        self._abort_turn_and_drain(proc, active_turn, was_first_turn)
                        raise AcpCancelledError('对话已取消')

                    if ev_type == 'eof':
                        turn_finished = True
                        with self._state_lock:
                            if self._proc is proc:
                                self._drop_process_locked()
                        raise AcpError('agy acp 进程意外退出' + self._format_stderr())

                    if ev_type == 'update':
                        upd = (
                            payload.get('update')
                            if isinstance(payload.get('update'), dict)
                            else payload
                        )
                        text_chunk = extract_text_from_update(upd)
                        if text_chunk:
                            got_delta = True
                            on_delta(text_chunk)
                            continue
                        narration = extract_tool_narration(upd, tool_cache)
                        if narration and on_tool is not None:
                            got_tool = True
                            on_tool(narration)
                        continue

                    if ev_type == 'permission':
                        perm = payload
                        if (
                            perm.tool_call_id
                            and perm.tool_call_id in tool_cache
                            and not perm.has_explicit_title
                        ):
                            perm.title = tool_cache[perm.tool_call_id].get('title') or perm.title

                        # 非工作模式、无可用选项、或未注册前端回调：立即默认拒绝，绝不自动授权
                        if (not use_work) or (not perm.options) or (on_permission is None):
                            with self._state_lock:
                                self._pending_permissions.pop(perm.perm_id, None)
                            rej_id = pick_reject_option_id(perm.options)
                            outcome = (
                                {'outcome': 'selected', 'optionId': rej_id}
                                if rej_id
                                else {'outcome': 'cancelled'}
                            )
                            perm.outcome = outcome
                            perm.resolved = True
                            perm.event.set()
                            self._reply_rpc_result(proc, perm.rpc_id, {'outcome': outcome})
                            continue

                        on_permission(
                            {
                                'id': perm.perm_id,
                                'title': perm.title,
                                'options': perm.options,
                            }
                        )

                        perm_deadline = min(deadline, time.monotonic() + self._permission_timeout)
                        while not perm.event.is_set():
                            if stop_event.is_set() or (is_disconnected and is_disconnected()):
                                stop_event.set()
                                aborted = True
                                self._abort_turn_and_drain(proc, active_turn, was_first_turn)
                                raise AcpCancelledError('等待权限确认期间客户端已断开或取消')

                            cur_now = time.monotonic()
                            if cur_now >= deadline:
                                aborted = True
                                self._abort_turn_and_drain(proc, active_turn, was_first_turn)
                                raise AcpTimeoutError('ACP 对话超时（权限未确认，已默认拒绝）')

                            if cur_now >= perm_deadline:
                                # 权限确认超时：默认拒绝，绝不自动放行
                                with self._state_lock:
                                    self._pending_permissions.pop(perm.perm_id, None)
                                    if not perm.resolved:
                                        rej_id = pick_reject_option_id(perm.options)
                                        perm.outcome = (
                                            {'outcome': 'selected', 'optionId': rej_id}
                                            if rej_id
                                            else {'outcome': 'cancelled'}
                                        )
                                        perm.resolved = True
                                        perm.event.set()
                                break

                            perm.event.wait(timeout=min(0.2, max(0.02, perm_deadline - cur_now)))

                        final_outcome = perm.outcome or {'outcome': 'cancelled'}
                        self._reply_rpc_result(proc, perm.rpc_id, {'outcome': final_outcome})
                        continue

                    if ev_type == 'prompt_done':
                        turn_finished = True
                        self._reject_turn_permissions(proc, turn_id, cancel_turn=True)
                        if 'error' in payload and payload['error'] is not None:
                            if was_first_turn:
                                with self._state_lock:
                                    self._session_id = None
                                    self._session_model = None
                            err = payload['error']
                            msg = (
                                err.get('message')
                                if isinstance(err, dict)
                                else str(err)
                            )
                            raise AcpError('ACP 对话失败：{}'.format(str(msg)[:260]))

                        res = payload.get('result') if isinstance(payload.get('result'), dict) else {}
                        stop_reason = str(res.get('stopReason') or '')
                        if stop_event.is_set() or stop_reason == 'cancelled':
                            if was_first_turn:
                                with self._state_lock:
                                    self._session_id = None
                                    self._session_model = None
                            if stop_event.is_set():
                                raise AcpCancelledError('客户端已取消')

                        if not got_delta:
                            fallback_text = res.get('text') or res.get('response')
                            if isinstance(fallback_text, str) and fallback_text.strip():
                                got_delta = True
                                on_delta(fallback_text)
                            elif not got_tool:
                                if was_first_turn:
                                    with self._state_lock:
                                        self._session_id = None
                                        self._session_model = None
                                raise AcpError('ACP 没有返回任何文字')

                        with self._state_lock:
                            self._turn_count += 1
                            if was_first_turn:
                                self._first_user_hash = first_hash
                            self._last_msg_count = check_count
                        return res
            finally:
                if prompt_sent and (not turn_finished) and (not aborted):
                    stop_event.set()
                    try:
                        self._abort_turn_and_drain(proc, active_turn, was_first_turn)
                    except Exception:
                        pass
                with self._state_lock:
                    if self._active_turn is active_turn:
                        self._active_turn = None
                self._reject_turn_permissions(proc, turn_id, cancel_turn=True)
        finally:
            self._turn_lock.release()
