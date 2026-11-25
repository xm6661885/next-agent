"""JSON-RPC 2.0 transport over authenticated newline-delimited TCP or local stdio subprocess."""
import asyncio
import inspect
import json
import logging
import os
import signal
from collections import deque

log = logging.getLogger(__name__)
LINE_LIMIT = 16 * 1024 * 1024


class AcpError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(message)


class AcpConnection:
    def __init__(self, on_request=None, on_notification=None):
        self.on_request, self.on_notification = on_request, on_notification
        self.proc = self.reader = self.writer = self.reader_task = self.stderr_task = None
        self.stderr_tail = deque(maxlen=10)
        self.closed = asyncio.get_running_loop().create_future()
        self.write_lock = asyncio.Lock()
        self.pending = {}
        self.handlers = {}  # request id -> Task
        self.counter = 0
        self.capabilities = {}
        self.info = None
        self.auth_methods = []

    async def open(self, host, port, token=''):
        if '\n' in token or '\r' in token: raise ValueError('token must be a single line')
        self.reader, self.writer = await asyncio.open_connection(host, port, limit=LINE_LIMIT)
        if token:
            self.writer.write(('AUTH ' + token + '\n').encode())
            await self.writer.drain()
        self.reader_task = asyncio.create_task(self._read())
        return self

    async def open_stdio(self, command, args=(), env=None, cwd=None):
        try:
            self.proc = await asyncio.create_subprocess_exec(
                command, *args,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env={**os.environ, **(env or {})}, cwd=cwd, limit=LINE_LIMIT, start_new_session=True)
        except FileNotFoundError as exc:
            raise ConnectionError(f'Command not found: {command}') from exc
        self.reader, self.writer = self.proc.stdout, self.proc.stdin
        self.stderr_task = asyncio.create_task(self._drain_stderr())
        self.reader_task = asyncio.create_task(self._read())
        return self

    async def _drain_stderr(self):
        async for raw in self.proc.stderr:
            line = raw.decode(errors='replace').rstrip()
            if line:
                self.stderr_tail.append(line)
                log.debug('acp stdio: %s', line)

    async def initialize(self, version=''):
        result = await self.request('initialize', {
            'protocolVersion': 1,
            'clientCapabilities': {'fs': {'readTextFile': False, 'writeTextFile': False}, 'terminal': False},
            'clientInfo': {'name': 'next-agent', 'version': version},
        })
        self.capabilities = result.get('agentCapabilities') or {}
        self.info = result.get('agentInfo')
        self.auth_methods = result.get('authMethods') or []
        if not isinstance(self.capabilities, dict) or not isinstance(self.capabilities.get('promptCapabilities') or {}, dict):
            raise ValueError('Invalid agent capabilities')
        return result

    async def _write(self, message):
        if self.closed.done() or not self.writer: raise ConnectionError('ACP connection is closed')
        line = (json.dumps(message, ensure_ascii=False) + '\n').encode()
        if len(line) > LINE_LIMIT: raise ValueError('ACP message exceeds 16 MB')
        async with self.write_lock:
            self.writer.write(line)
            await self.writer.drain()

    async def begin_request(self, method, params):
        self.counter += 1
        rid = self.counter
        future = asyncio.get_running_loop().create_future()
        self.pending[rid] = future
        try:
            await self._write({'jsonrpc': '2.0', 'id': rid, 'method': method, 'params': params})
        except BaseException:
            self.pending.pop(rid, None)
            if future.done() and not future.cancelled(): future.exception()
            else: future.cancel()
            raise
        return future

    async def request(self, method, params):
        future = await self.begin_request(method, params)
        try: return await future
        finally:
            for rid, pending in list(self.pending.items()):
                if pending is future: self.pending.pop(rid, None)

    async def notify(self, method, params):
        await self._write({'jsonrpc': '2.0', 'method': method, 'params': params})

    async def _server_request(self, message):
        rid = message['id']
        response = {'jsonrpc': '2.0', 'id': rid}
        try:
            if not self.on_request: raise AcpError(-32601, 'Method not found')
            params = message.get('params')
            result = self.on_request(message['method'], {} if params is None else params)
            response['result'] = await result if inspect.isawaitable(result) else result
        except asyncio.CancelledError:
            response['error'] = {'code': -32800, 'message': 'Request cancelled'}
        except AcpError as exc:
            response['error'] = {'code': exc.code, 'message': exc.message}
        except (TypeError, KeyError, ValueError):
            response['error'] = {'code': -32602, 'message': 'Invalid params'}
        except Exception:
            response['error'] = {'code': -32603, 'message': 'Internal error'}
        try: await self._write(response)
        except (ConnectionError, OSError): pass

    async def _read(self):
        error = ConnectionError('ACP connection closed')
        try:
            while True:
                line = await self.reader.readline()
                if not line: break
                if len(line) > LINE_LIMIT: raise ValueError('ACP line exceeds 16 MB')
                message = json.loads(line)
                if not isinstance(message, dict) or message.get('jsonrpc') != '2.0':
                    raise ValueError('Invalid JSON-RPC message')
                if 'method' in message:
                    params = message.get('params')
                    if not isinstance(message['method'], str) or (params is not None and not isinstance(params, dict)):
                        raise ValueError('Invalid JSON-RPC request')
                    params = {} if params is None else params
                    if 'id' in message:
                        rid = message['id']
                        if not isinstance(rid, (int, str)): raise ValueError('Invalid request id')
                        task = asyncio.create_task(self._server_request(message))
                        self.handlers[rid] = task
                        task.add_done_callback(lambda _, k=rid: self.handlers.pop(k, None))
                    elif message['method'] == '$/cancel_request':
                        target = self.handlers.get(params.get('requestId'))
                        if target and not target.done(): target.cancel()
                    elif self.on_notification:
                        result = self.on_notification(message['method'], params)
                        if inspect.isawaitable(result): await result
                else:
                    rid = message.get('id')
                    if not isinstance(rid, (int, str)): raise ValueError('Invalid response id')
                    if ('error' in message) == ('result' in message): raise ValueError('Invalid JSON-RPC response')
                    if 'error' in message:
                        err = message['error']
                        if not isinstance(err, dict) or not isinstance(err.get('code'), int) or not isinstance(err.get('message'), str):
                            raise ValueError('Invalid JSON-RPC error')
                    else:
                        res = message['result']
                        if res is not None and not isinstance(res, dict):
                            raise ValueError('Invalid ACP result')
                    future = self.pending.pop(rid, None)
                    if future and not future.done():
                        if 'error' in message: future.set_exception(AcpError(err['code'], err['message']))
                        else: future.set_result({} if message['result'] is None else message['result'])
            if self.proc and self.stderr_tail:
                error = ConnectionError('ACP process closed: ' + ' | '.join(list(self.stderr_tail)[-3:]))
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            error = ConnectionError(f'ACP connection failed: {exc}')
        finally:
            for future in self.pending.values():
                if not future.done(): future.set_exception(error)
            self.pending.clear()
            if self.writer and not self.writer.is_closing(): self.writer.close()
            if not self.closed.done(): self.closed.set_result(error)

    async def close(self):
        if self.reader_task and not self.reader_task.done(): self.reader_task.cancel()
        if self.reader_task: await asyncio.gather(self.reader_task, return_exceptions=True)
        for task in list(self.handlers.values()): task.cancel()
        await asyncio.gather(*list(self.handlers.values()), return_exceptions=True)
        self.handlers.clear()
        if self.proc:
            if self.proc.returncode is None:
                if self.writer and not self.writer.is_closing(): self.writer.close()
                try:
                    await asyncio.wait_for(self.proc.wait(), 2)
                except asyncio.TimeoutError:
                    try: os.killpg(self.proc.pid, signal.SIGTERM)
                    except ProcessLookupError: pass
                    except OSError: self.proc.terminate()
                    try:
                        await asyncio.wait_for(self.proc.wait(), 2)
                    except asyncio.TimeoutError:
                        try: os.killpg(self.proc.pid, signal.SIGKILL)
                        except ProcessLookupError: pass
                        except OSError: self.proc.kill()
                        await self.proc.wait()
            else:
                await self.proc.wait()
        elif self.writer:
            if not self.writer.is_closing(): self.writer.close()
            try: await self.writer.wait_closed()
            except (ConnectionError, OSError): pass
        if self.stderr_task and not self.stderr_task.done(): self.stderr_task.cancel()
        if self.stderr_task: await asyncio.gather(self.stderr_task, return_exceptions=True)
        if not self.closed.done(): self.closed.set_result(ConnectionError('ACP connection closed'))
