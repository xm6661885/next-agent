"""Claude session WebSocket handler."""
import asyncio
from fastapi import WebSocket, WebSocketDisconnect


async def claude_session_socket(ws: WebSocket, sid, rm, store):
    runtime = rm.get_or_create(sid)
    queue = asyncio.Queue(maxsize=1000)
    runtime.subscribers.add(queue)
    runtime.viewers += 1
    rm.mark_read(runtime)
    rm.warm(runtime)
    try:
        first = await ws.receive_json()
        if first.get('type') != 'resume':
            await ws.send_json({'type': 'error', 'message': 'First message must be resume'})
            return
        seq = first.get('seq') or 0
        ring = list(runtime.ring)
        if seq and (not ring or seq >= ring[0]['seq'] - 1 and seq <= runtime.seq):
            for event in ring:
                if event['seq'] > seq: await ws.send_json(event)
            baseline = ring[-1]['seq'] if ring else seq
        else:
            snapshot = await runtime.snapshot()
            await ws.send_json(snapshot)
            baseline = snapshot['seq']
        await ws.send_json({'type': 'resumed', 'seq': baseline})
        buffered = []
        while not queue.empty():
            event = queue.get_nowait()
            if event.get('seq', 0) > baseline: buffered.append(event)
        for event in buffered: queue.put_nowait(event)

        async def sender():
            while True:
                event = await queue.get()
                if event.get('type') == '__overflow__':
                    await ws.close(code=1013)
                    return
                await ws.send_json(event)

        send_task = asyncio.create_task(sender())
        try:
            while True:
                msg = await ws.receive_json()
                typ = msg.get('type')
                req_id = msg.get('req_id')
                try:
                    if typ == 'resume':
                        seq = msg.get('seq') or 0
                        ring = list(runtime.ring)
                        if seq and ring and seq >= ring[0]['seq'] - 1 and seq <= runtime.seq:
                            for event in ring:
                                if event['seq'] > seq: await ws.send_json(event)
                        else: await ws.send_json(await runtime.snapshot())
                        await ws.send_json({'type': 'resumed', 'seq': runtime.seq})
                    elif typ == 'send':
                        attachments = [store.get_upload(sid, fid) for fid in msg.get('attachments', [])]
                        content = store.build_claude_content(msg.get('text', ''), attachments)
                        if not content: raise ValueError('Message is empty')
                        if not runtime.session['title']:
                            runtime.session['title'] = (msg.get('text') or attachments[0]['name'])[:60]
                            store.update(sid, title=runtime.session['title'])
                            rm.session_state(runtime)
                            rm.auto_title(runtime, msg.get('text', ''))
                        now_flag = bool(msg.get('now')) and runtime.state == 'running'
                        pending = runtime.emit(runtime.items.pending_user(
                            msg.get('text', ''),
                            [{k: a[k] for k in ('id', 'name', 'mime', 'size', 'path', 'url', 'is_image')} for a in attachments],
                            msg.get('client_id'), queued=runtime.state in ('running', 'interrupting') and not now_flag))
                        runtime.submit(('send', {'content': content, 'item': pending['item']['id'], 'priority': 'now' if now_flag else None}, req_id, queue))
                    elif typ == 'compact':
                        if not runtime.session.get('sdk_session_id'): raise ValueError('Nothing to compact yet')
                        runtime.submit(('send', {'content': '/compact', 'compact': True}, req_id, queue))
                    elif typ == 'edit':
                        uuid = msg.get('uuid')
                        if not isinstance(uuid, str) or not uuid.strip(): raise ValueError('uuid is required')
                        attachments = [store.get_upload(sid, fid) for fid in msg.get('attachments', [])]
                        content = store.build_claude_content(msg.get('text', ''), attachments)
                        if not content: raise ValueError('Message is empty')
                        runtime.submit(('edit', {
                            'uuid': uuid, 'content': content, 'text': msg.get('text', ''),
                            'attachments': [{k: a[k] for k in ('id', 'name', 'mime', 'size', 'path', 'url', 'is_image')} for a in attachments],
                            'client_id': msg.get('client_id'), 'rewind_files': bool(msg.get('rewind_files')),
                        }, req_id, queue))
                    elif typ in ('cancel_queued', 'send_now'):
                        if not isinstance(msg.get('id'), str): raise ValueError('id is required')
                        runtime.submit((typ, msg['id'], req_id, queue))
                    elif typ in ('interrupt', 'set_mode', 'set_model', 'set_effort', 'stop_task', 'rewind'):
                        field = {'set_mode': 'mode', 'set_model': 'model', 'set_effort': 'effort', 'stop_task': 'task_id', 'rewind': 'uuid'}.get(typ)
                        if field and field not in msg: raise ValueError(f'{field} is required')
                        runtime.submit((typ, msg[field], req_id, queue) if field else (typ, None, req_id, queue))
                    elif typ == 'permission_reply':
                        if not runtime.permissions.reply(msg.get('id'), msg.get('decision', 'deny'),
                                                         msg.get('message', ''), msg.get('answers'), msg.get('mode')):
                            raise ValueError('Permission request is not pending')
                    elif typ == 'ping':
                        await ws.send_json({'type': 'pong', 'seq': runtime.seq})
                    else:
                        raise ValueError('Unknown command')
                except Exception as exc:
                    await ws.send_json({'type': 'error', 'req_id': req_id, 'message': str(exc), 'seq': runtime.seq})
        finally:
            send_task.cancel()
    except WebSocketDisconnect:
        pass
    finally:
        runtime.viewers -= 1
        runtime.subscribers.discard(queue)
