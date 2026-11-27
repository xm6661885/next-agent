import asyncio
import pytest
from conftest import FakeClaudeSDKClient
from test_runtime import until, result

def test_external_auth(client):
    assert client.get('/api/external/send',params={'prompt':'hi','agent_id':'claude','key':'x'}).status_code==403
    client.post('/api/login',json={'password':'070827'})
    assert client.patch('/api/config',json={'server':{'api_key':'secret'}}).status_code==200
    client.cookies.clear()
    assert client.get('/api/external/send',params={'prompt':'hi','agent_id':'claude','key':'bad'}).status_code==401
    assert client.get('/api/external/send',params={'prompt':'hi','agent_id':'nope','key':'secret'}).status_code==404
    r=client.get('/api/external/send',params={'prompt':'hi','agent_id':'claude','key':'secret'})
    assert r.status_code==200 and r.text=='Message Sent' and r.headers['x-session-id']

@pytest.mark.asyncio
async def test_external_strictly_serial(app):
    manager=app.state.agents
    rm=manager.claude_kind.rm
    s1=manager.external_send('claude','one')
    s2=manager.external_send('claude','two')
    assert s1!=s2
    await until(lambda:len(FakeClaudeSDKClient.instances)==1 and FakeClaudeSDKClient.instances[0].queries)
    await asyncio.sleep(.1)
    assert len(FakeClaudeSDKClient.instances)==1   # second waits for first turn
    FakeClaudeSDKClient.instances[0].push(result(s1,.1))
    await until(lambda:len(FakeClaudeSDKClient.instances)==2 and FakeClaudeSDKClient.instances[1].queries)
    assert rm.runtimes[s2].session['title']=='two'
    FakeClaudeSDKClient.instances[1].push(result(s2,.1))
    await until(lambda:rm.runtimes[s2].state=='idle')
    await manager.shutdown()

def test_external_custom_session_id(client):
    client.post('/api/login',json={'password':'070827'})
    client.patch('/api/config',json={'server':{'api_key':'secret'}})
    client.cookies.clear()
    q={'prompt':'hi','agent_id':'claude','key':'secret'}
    assert client.get('/api/external/send',params={**q,'session_id':'bad/id'}).status_code==400
    r=client.get('/api/external/send',params={**q,'session_id':'123@chatroom'})
    assert r.status_code==200 and r.headers['x-session-id']=='123@chatroom'
    sessions=client.app.state.store.sessions
    assert sessions['123@chatroom']['origin']=='external'
    r=client.get('/api/external/send',params={**q,'session_id':'123@chatroom'})
    assert r.headers['x-session-id']=='123@chatroom' and len([s for s in sessions if s=='123@chatroom'])==1

@pytest.mark.asyncio
async def test_external_custom_id_uses_uuid_for_cli(app):
    from uuid import UUID
    manager=app.state.agents
    rm=manager.claude_kind.rm
    sid=manager.external_send('claude','hi','wxid_abc')
    await until(lambda:FakeClaudeSDKClient.instances and FakeClaudeSDKClient.instances[0].queries)
    UUID(FakeClaudeSDKClient.instances[0].options.session_id)
    FakeClaudeSDKClient.instances[0].push(result(sid,.1))
    await until(lambda:rm.runtimes[sid].state=='idle')
    await manager.shutdown()


def test_external_asr(client, monkeypatch):
    import base64
    import io
    import math
    import struct
    import wave
    import httpx
    from server.asr import transcribe as tr

    def make_wav(amp=8000, sec=0.1):
        buf = io.BytesIO()
        with wave.open(buf, 'wb') as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b''.join(struct.pack('<h', int(amp * math.sin(i * 2 * math.pi * 440 / 16000)))
                                   for i in range(int(16000 * sec))))
        return buf.getvalue()

    calls = []
    def handler(req):
        calls.append(req)
        return httpx.Response(200, json={'text': f'  transcribed {len(calls)}  '})

    monkeypatch.setattr(tr, 'transport', httpx.MockTransport(handler))
    monkeypatch.setattr(tr, '_sem', asyncio.Semaphore(1))

    wav = make_wav()
    b64 = base64.b64encode(wav).decode()

    # Disabled when server.api_key is empty
    assert client.get('/api/external/asr', params={'base64': b64, 'key': 'x'}).status_code == 403

    # Configure external key, but ASR provider key is still empty -> 503
    client.post('/api/login', json={'password': '070827'})
    assert client.patch('/api/config', json={'server': {'api_key': 'secret'}}).status_code == 200
    client.cookies.clear()
    assert client.get('/api/external/asr', params={'base64': b64, 'key': 'bad'}).status_code == 401
    assert client.get('/api/external/asr', params={'base64': b64, 'key': 'secret'}).status_code == 503

    # Configure ASR provider key
    client.post('/api/login', json={'password': '070827'})
    assert client.patch('/api/asr/settings', json={'api_base': 'https://asr.test/v1', 'api_key': 'asr-secret'}).status_code == 200
    client.cookies.clear()

    # 1. GET ?base64=...&key=... (also verify space-instead-of-plus and data URL tolerance)
    b64_mangled = 'data:audio/wav;base64,' + b64.replace('+', ' ') + '\n'
    r = client.get('/api/external/asr', params={'base64': b64_mangled, 'key': 'secret', 'language': 'zh'})
    assert r.status_code == 200
    assert r.headers['content-type'].startswith('text/plain')
    assert r.text == 'transcribed 1'
    assert b'name="language"\r\n\r\nzh' in calls[-1].content

    # 2. POST raw binary body with ?key=... (Apple Shortcuts "File" body)
    r = client.post('/api/external/asr', params={'key': 'secret'}, content=wav, headers={'Content-Type': 'audio/wav'})
    assert r.status_code == 200 and r.text == 'transcribed 2'

    # 3. POST multipart file with X-API-Key header
    r = client.post('/api/external/asr', files={'file': ('voice.wav', wav, 'audio/wav')}, headers={'X-API-Key': 'secret'})
    assert r.status_code == 200 and r.text == 'transcribed 3'

    # 4. POST JSON with base64 and key
    r = client.post('/api/external/asr', json={'base64': base64.urlsafe_b64encode(wav).decode().rstrip('='), 'key': 'secret'})
    assert r.status_code == 200 and r.text == 'transcribed 4'

    # 5. POST form-urlencoded with base64 and key
    r = client.post('/api/external/asr', data={'base64': b64, 'key': 'secret'})
    assert r.status_code == 200 and r.text == 'transcribed 5'

    # 6. Silent audio returns empty plain text without calling upstream
    before = len(calls)
    r = client.post('/api/external/asr', params={'key': 'secret'}, content=make_wav(amp=0), headers={'Content-Type': 'audio/wav'})
    assert r.status_code == 200 and r.text == '' and len(calls) == before

    # 7. Error cases: missing audio, invalid base64, non-audio bytes
    assert client.get('/api/external/asr', params={'key': 'secret'}).status_code == 400
    assert client.get('/api/external/asr', params={'key': 'secret', 'base64': 'not!valid!b64'}).status_code == 400
    assert client.post('/api/external/asr', params={'key': 'secret'}, content=b'not audio', headers={'Content-Type': 'application/octet-stream'}).status_code == 400

    # No recordings persisted in Speech to text history, and tmp dir cleaned up
    assert list(client.app.state.core.modules['asr'].store.recordings.iterdir()) == []
    tmp_dir = client.app.state.paths.root / 'asr' / 'tmp'
    assert not tmp_dir.exists() or list(tmp_dir.iterdir()) == []
