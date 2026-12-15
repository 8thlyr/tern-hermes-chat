"""No credentials, Telegram transport, provider call or installed service. Run via ./check."""
import asyncio
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import gettempdir

ROOT = Path(__file__).resolve().parents[1]
HOME = Path.home().resolve()
STATE = Path(os.environ['HERMES_HOME']).resolve()
if not (HOME.is_relative_to(Path(gettempdir())) and STATE == HOME / '.hermes' and not any(STATE.iterdir())):
    raise SystemExit('Requires an empty disposable home from ./check')
SOURCE = Path(os.environ['HERMES_CHAT_SOURCE'])
sys.path.insert(0, str(SOURCE))
import hermes_bootstrap  # noqa: F401,E402
from hermes_constants import get_hermes_home
from datetime import datetime
from gateway.config import Platform
from gateway.session import SessionEntry, SessionSource
from persistence_assembly import open_persistence, profile_scope
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from hermes_cli.gateway_runtime_start import on_demand_run_flags


async def stop(proc):
    if proc.returncode is None:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except TimeoutError:
            proc.kill()
            await proc.wait()


async def exercise():
    proc = await asyncio.create_subprocess_exec(str(ROOT / 'hermes-bridge'), 'default', '42', cwd=HOME,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)

    async def receive(kind):
        while line := await proc.stdout.readline():
            event = json.loads(line)
            if event['type'] == kind:
                return event
            if event['type'] in ('submit_error', 'error'):
                raise AssertionError('owner refused ' + kind + ': ' + event['message'])
        raise AssertionError('bridge exited before ' + kind)

    def send(**cmd):
        proc.stdin.write((json.dumps({**cmd, 'binding': snap['binding'], 'generation': snap['generation']}) + '\n').encode())

    try:
        async with asyncio.timeout(25):
            snap = await receive('snapshot')
            assert snap['session_id'] == 'sample-chat' and snap['hidden'] > 0
            assert snap['turns'][-1]['parts'][-1]['text'] == 'answer 15'
            send(op='load_more')
            page = await receive('history')
            assert page['hidden'] == 0 and page['turns'][0]['text'] == 'question 0'
            send(op='send', request_id='1', text='/status')
            reply = await receive('slash_result')
            assert reply['ok'] and reply['output'] and reply['request_id'] == '1'
            send(op='send', request_id='2', text='/compress here 2 --preview')
            assert (await receive('submitted'))['request_id'] == '2'
            preview = await receive('slash_result')
            assert preview['ok'] and '28 of 32' in preview['output'], preview
            print('PASS: native /compress preview:', preview['output'][:240])
            send(op='refresh')
            refreshed = await receive('snapshot')
            assert len(refreshed['turns']) == 32 and refreshed['hidden'] == 0
            snap = refreshed
            send(op='send', request_id='3', text='/compress')
            # Immediately submit two follow-ups with the pre-compression snapshot.
            # A start or completion racing either write must not turn it into a steer.
            for rid in ('4', '5'):
                send(op='send', request_id=rid, text='after compression ' + rid, queue=True)
            seen = []
            applied = None
            while len(seen) < 2 or not applied:
                event = json.loads(await proc.stdout.readline())
                assert event['type'] not in ('error', 'submit_error'), event
                if event['type'] == 'slash_result' and event['request_id'] == '3':
                    applied = event
                if event['type'] == 'submitted' and event['request_id'] in ('4', '5'):
                    assert event['admission_id'] and event['status'] in ('queued', 'started', 'terminal'), event
                    seen.append((event['request_id'], event['admission_id'], event['status']))
            assert [row[0] for row in seen] == ['4', '5'] and seen[0][1] != seen[1][1], seen
            print('PASS: compression follow-ups accepted in order:', [row[2] for row in seen])
            assert applied['request_id'] == '3' and 'provider' in applied['output'].lower(), applied
            print('PASS: bare /compress reached the provider check in the credential-free owner')
            send(op='refresh')
            snap = await receive('snapshot')
            send(op='send', request_id='6', running=bool(snap.get('running')), text='Synthetic text admission', queue=True)
            receipt = await receive('submitted')
            assert receipt['request_id'] == '6' and receipt['admission_id']
            assert receipt['status'] in ('queued', 'started', 'terminal')
            send(op='refresh')
            snap = await receive('snapshot')
            send(op='send', request_id='7', running=bool(snap.get('running')), text='Synthetic queued shortcut', queue=True)
            queued = await receive('submitted')
            assert queued['request_id'] == '7' and queued['admission_id']
            assert queued['status'] in ('queued', 'started', 'terminal')
            if snap.get('running'):
                assert queued['status'] == 'queued', queued
            print('PASS: disposable owner accepted queued shortcut admission (running=%s, status=%s)' % (snap.get('running'), queued['status']))
            proc.stdin.close()
            assert await proc.wait() == 0
    finally:
        await stop(proc)


async def main():
    assert get_hermes_home().resolve() == STATE
    key = 'agent:main:telegram:dm:sample'
    source = SessionSource(platform=Platform.TELEGRAM, chat_id='sample', chat_type='dm', user_id='42')
    entry = SessionEntry(key, 'sample-chat', datetime.now(), datetime.now(),
                         platform=Platform.TELEGRAM, origin=source)
    with open_persistence(profile_scope(home=STATE), eager=True) as db:
        db.sessions.create(NewSession('sample-chat', 'telegram', session_key=key, chat_id='sample',
                                      chat_type='dm', origin=source.to_dict()))
        for i in range(16):
            db.messages.append('sample-chat', NewMessage('user', f'question {i}'))
            db.messages.append('sample-chat', NewMessage('assistant', f'answer {i}'))
    with sqlite3.connect(STATE / 'state.db') as db:
        db.execute('INSERT INTO gateway_routing(session_key,entry_json,updated_at) VALUES (?,?,1)',
                   (key, json.dumps(entry.to_dict())))
    gateway = await asyncio.create_subprocess_exec(sys.executable, '-B', '-m', 'hermes_cli.main',
        'gateway', 'run', *on_demand_run_flags(sessions_only=True), cwd=SOURCE, env={**os.environ, 'TELEGRAM_ALLOWED_USERS': '42'},
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    try:
        await exercise()
        assert gateway.returncode is None
        print('PASS: disposable Hermes owner + bridge: attach, history, /status, refresh, text admission, EOF')
    finally:
        await stop(gateway)


if __name__ == '__main__':
    asyncio.run(main())
