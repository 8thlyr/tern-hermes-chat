import asyncio
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import chat_transcript as transcript
import hermes_bridge as bridge
from test_bridge import _FakeClient


class Lifecycle(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.b = b = bridge.HermesBridge('other')
        b.binding, b.session_id, b.subscription_id = 'binding', 'sample', 'sub'
        b.session_key, b.stored_session_id = 'route', 'sample'
        b.execution_generation, b.epoch, b.running = 7, 'epoch', True
        self.client = b.client = _FakeClient({})
        self.events = []
        self.enterContext(patch.object(bridge, 'emit', side_effect=self.events.append))
        self.route = self.enterContext(patch.object(bridge.routes, 'session_id', return_value='sample'))
        self.enterContext(patch.object(b, '_schedule_resync'))
        self.enterContext(patch.object(b, '_sync_bg_workers'))

    async def command(self, op='send', **params):
        await self.b.handle_command(dict({'op': op, 'binding': 'binding', 'generation': 7,
            'request_id': '1', 'text': 'adjust', 'running': True}, **params))

    async def frame(self, kind, seq, gen=7, sid='sample', **payload):
        await self.b.handle_gateway_frame({'method': 'event', 'params': {
            'type': kind, 'session_id': sid, 'execution_generation': gen,
            'replay_epoch': 'epoch', 'seq': seq, 'payload': payload}})

    async def test_steer_is_bound_and_not_duplicated(self):
        self.client.responses['session.steer'] = {'status': 'queued'}
        await asyncio.gather(self.command(), self.command())
        self.assertEqual(self.client.calls, [('session.steer', dict(session_id='sample', profile='other',
            execution_generation=7, text='adjust'))])
        self.assertEqual(self.events[0]['status'], 'steered')
        self.assertTrue(self.b.running)

    async def test_no_fallback_after_ambiguous_or_refused_delivery(self):
        for i, reply in enumerate((TimeoutError(), {'status': 'rejected'},
                {'status': 'rejected', 'delivered': False}, bridge.GatewayRPCError('permission_denied', 4010)), 1):
            self.client.responses['session.steer'] = reply
            await self.command(request_id=str(i))
            self.assertEqual(self.events[-1]['type'], 'submit_error')
            self.assertEqual(self.events[-1]['uncertain'], i <= 2)
            self.assertEqual(self.events[-1]['request_id'], str(i))
        self.assertEqual([m for m, _ in self.client.calls], ['session.steer'] * 4)

    async def test_plain_text_after_failed_upload_does_not_inherit_staged_media(self):
        self.b.running = False
        self.client.responses['image.attach_bytes'] = {'path': 'staged', 'mime': 'image/png'}
        self.client.responses['prompt.submit'] = {'status': 'queued', 'admission_id': 'text'}
        with TemporaryDirectory() as tmp:
            first = Path(tmp) / 'first.png'
            first.write_bytes(b'image')
            await self.command(running=False, images=[
                {'path': str(first), 'sha256': sha256(b'image').hexdigest()},
                {'path': str(first.with_name('missing.png')), 'sha256': sha256(b'other').hexdigest()},
            ])
        self.assertEqual(self.events[-1]['type'], 'submit_error')
        await self.command(running=False, request_id='2')
        self.assertEqual([method for method, _ in self.client.calls], ['image.attach_bytes', 'prompt.submit'])
        self.assertIsNone(self.client.calls[-1][1]['attachments'])
        self.assertEqual(self.events[-1]['admission_id'], 'text')

    async def test_refusal_exposes_reason_but_not_diagnostic_data(self):
        self.b.running = False
        self.client.responses['prompt.submit'] = bridge.GatewayRPCError('invalid_params', 4001, {'detail': 'sample detail'})
        await self.command(running=False)
        self.assertIn('invalid_params', self.events[-1]['message'])
        self.assertNotIn('sample detail', self.events[-1]['message'])
        self.assertFalse(self.events[-1]['uncertain'])

    async def test_post_admission_storage_failure_is_not_safe_to_resend(self):
        for n, reason in enumerate(('storage_unavailable', 'internal_error', 'queue_full'), 1):
            self.client.responses['prompt.submit'] = bridge.GatewayRPCError('request_failed', data={'reason': reason})
            await self.command(queue=True, request_id=str(n))
            self.assertEqual(self.events[-1]['type'], 'submit_error')
            self.assertEqual(self.events[-1]['uncertain'], reason != 'queue_full')
        self.assertEqual([method for method, _ in self.client.calls], ['prompt.submit'] * 3)

    async def test_approval_choices_and_scope_survive_refresh(self):
        prompt = dict(prompt_id='ticket:1', choices=['once', 'deny'], command='example',
                      description='Read the selected file')
        await self.frame('approval.request', 1, **prompt)
        live = self.events[-1]
        self.b._emit_snapshot([dict(prompt, kind='approval')], [])
        resumed = self.events[-1]['approvals'][0]
        self.assertEqual(live, dict(resumed, type='approval_request'))
        self.assertEqual(resumed['choices'], ['once', 'deny'])
        self.assertEqual(resumed['reason'], prompt['description'])
        self.assertEqual(resumed['execution_generation'], 7)

    async def test_approval_cannot_answer_a_previous_turn(self):
        await self.command('approve', execution_generation=6, prompt_id='ticket:1', choice='once')
        self.assertEqual(self.events[-1]['type'], 'error')
        self.assertFalse(self.client.calls)
        await self.command('approve', execution_generation=7, prompt_id='ticket:2', choice='deny')
        self.assertEqual(self.events[-1], {'type': 'approval_settled', 'prompt_id': 'ticket:2'})
        self.assertEqual(self.client.calls[0][1]['choice'], 'deny')

    async def test_lost_slash_reply_is_not_a_prompt(self):
        self.client.responses['slash.exec'] = TimeoutError()
        await self.command(text='/example')
        self.assertTrue(self.events[-1]['uncertain'])
        self.assertEqual([m for m, _ in self.client.calls], ['slash.exec'])

    async def test_idle_queue_receipt_and_held_queue(self):
        self.b.running = False
        self.client.responses['prompt.submit'] = {'status': 'queued', 'admission_id': 'a'}
        await self.command(running=False)
        self.assertIsNone(self.client.calls[0][1]['attachments'])
        self.assertEqual(self.events[-1]['status'], 'queued')
        await self.frame('session.info', 1, pending=[dict(admission_id='a', status='queued', text='adjust')], queue_held=True)
        self.assertEqual(self.events[-1]['items'][0]['id'], 'a')
        self.assertTrue(self.events[-1]['held'])

    async def test_cancel_preserves_partial_until_settlement(self):
        await self.frame('message.delta', 1, delta='partial')
        await self.command('interrupt')
        await self.command('interrupt')
        self.assertTrue(self.b.running)
        self.assertEqual(self.client.calls, [('session.interrupt', dict(session_id='sample', profile='other',
            execution_generation=7, hold_queue=True))])
        await self.frame('message.complete', 2, status='interrupted')
        self.assertFalse(self.b.running)
        self.assertEqual(self.events[-1]['warning'], 'Stopped.')
        self.assertEqual([e['text'] for e in self.events if e['type'] == 'delta'], ['partial'])

    async def test_generation_sequence_and_session_isolation(self):
        await self.frame('message.delta', 1, delta='one')
        await self.frame('message.delta', 1, delta='replay')
        await self.frame('message.delta', 2, sid='foreign', delta='foreign')
        await self.frame('message.delta', 3, gen=6, delta='stale')
        await self.frame('tool.start', 4, tool='read', tool_call_id='t')
        await self.frame('tool.complete', 5, tool='read', tool_call_id='t')
        await self.frame('message.complete', 6, text='final')
        await self.frame('message.delta', 7, delta='late')
        await self.frame('message.start', 8, gen=8)
        await self.frame('message.complete', 9, gen=7, text='old')
        self.assertEqual([e['type'] for e in self.events], ['delta','tool_event','tool_event','turn_complete','turn_start'])
        self.assertEqual(self.events[0]['text'], 'one')
        self.assertTrue(self.b.running)
        self.assertEqual(self.b.execution_generation, 8)

    async def test_stale_command_cannot_cross_binding_or_rotation(self):
        await self.command(binding='old')
        await self.command(request_id='2', generation=6)
        self.route.return_value = 'new'
        await self.command(request_id='3')
        self.assertEqual(self.client.calls, [])
        self.assertEqual([e['type'] for e in self.events], ['submit_error'] * 3)

    async def test_compression_started_elsewhere_is_detected_on_resume_and_live(self):
        pending = [dict(status='started', text='/compact here 2', admission_id='cmd')]
        self.b._emit_snapshot([], pending)
        self.assertTrue(self.events[-1]['compressing'])
        await self.frame('session.info', 1, pending=pending)
        self.assertTrue(self.events[-1]['compressing'])
        pending[0]['status'] = 'queued'
        await self.frame('session.info', 2, pending=pending)
        self.assertFalse(self.events[-1]['compressing'])
        self.assertEqual(self.events[-1]['items'][0]['id'], 'cmd')

    async def test_compression_queues_in_order_across_start_race(self):
        self.b.running = False
        self.client.responses['prompt.submit'] = {'status': 'started', 'admission_id': 'comp'}
        await self.command(text='/compact', running=False)
        await self.frame('message.start', 1, gen=8, text='/compact')
        for n, body in enumerate(('first', 'second'), 2):
            self.client.responses['prompt.submit'] = {'status': 'queued', 'admission_id': str(n)}
            await self.command(request_id=str(n), text=body, running=n == 3, generation=7 if n == 2 else 8, queue=True)
        self.assertEqual([(m, p['text'], p.get('queued')) for m,p in self.client.calls], [
            ('prompt.submit', '/compact', None), ('prompt.submit', 'first', True), ('prompt.submit', 'second', True)])
        await self.frame('message.complete', 2, gen=8, admission_id='comp', text='done')
        self.assertFalse(self.b._compress_requests)
        self.route.return_value = 'another-chat'
        await self.command(request_id='4', queue=True)
        self.assertEqual(self.events[-1]['type'], 'submit_error')
        self.assertEqual(len(self.client.calls), 3)

    async def test_queue_shortcut_queues_while_busy_without_steer(self):
        self.client.responses['prompt.submit'] = {'status': 'queued', 'admission_id': 'qadm'}
        await self.command(request_id='11', text='later\nlines', queue=True)
        self.assertEqual(self.client.calls, [('prompt.submit', dict(session_id='sample', profile='other',
            text='later\nlines', submission_id='binding-11', attachments=None, queued=True))])
        self.assertEqual(self.events[-1]['type'], 'submitted')
        self.assertEqual(self.events[-1]['status'], 'queued')
        self.assertEqual(self.events[-1]['admission_id'], 'qadm')
        self.assertTrue(self.b.running)

    async def test_queue_shortcut_runs_literally_when_idle(self):
        self.b.running = False
        self.client.responses['prompt.submit'] = {'status': 'started', 'admission_id': 'i1'}
        await self.command(request_id='12', running=False, text='/status literal', queue=True)
        self.assertEqual([m for m, _ in self.client.calls], ['prompt.submit'])
        self.assertEqual(self.client.calls[0][1]['queued'], True)
        self.assertEqual(self.client.calls[0][1]['text'], '/status literal')
        self.assertEqual(self.events[-1]['status'], 'started')

    async def test_queue_shortcut_is_visible_and_never_falls_back_on_ambiguity(self):
        self.client.responses['prompt.submit'] = TimeoutError()
        await self.command(request_id='13', text='once', queue=True)
        self.assertEqual([m for m, _ in self.client.calls], ['prompt.submit'])
        self.assertEqual(self.events[-1]['type'], 'submit_error')
        self.assertTrue(self.events[-1]['uncertain'])
        self.client.responses['prompt.submit'] = {'status': 'rejected'}
        await self.command(request_id='14', text='once more', queue=True)
        self.assertEqual([m for m, _ in self.client.calls], ['prompt.submit', 'prompt.submit'])
        self.assertTrue(self.events[-1]['uncertain'])

    async def test_changed_image_never_uploads_bytes_the_user_did_not_preview(self):
        with TemporaryDirectory() as tmp:
            image = Path(tmp) / 'shot.png'
            image.write_bytes(b'new private content')
            await self.command(queue=True, images=[{'path': str(image), 'sha256': sha256(b'preview').hexdigest()}])
        self.assertFalse(self.client.calls)
        self.assertFalse(self.events[-1]['uncertain'])
        self.assertIn('image changed', self.events[-1]['message'])

    async def test_queue_shortcut_preserves_attachments(self):
        self.client.responses.update({
            'image.attach_bytes': {'path': 'staged', 'mime': 'image/png'},
            'prompt.submit': {'status': 'queued', 'admission_id': 'qimg'},
        })
        with TemporaryDirectory() as tmp:
            image = Path(tmp) / 'shot.png'
            image.write_bytes(b'image')
            await self.command(request_id='15', text='look', queue=True,
                               images=[{'path': str(image), 'sha256': sha256(b'image').hexdigest()}])
        self.assertEqual([m for m, _ in self.client.calls], ['image.attach_bytes', 'prompt.submit'])
        self.assertNotIn('session.steer', [m for m, _ in self.client.calls])
        submit = self.client.calls[-1][1]
        self.assertTrue(submit['queued'])
        self.assertEqual(submit['text'], 'look')
        self.assertEqual(len(submit['attachments']), 1)

    async def test_missing_profile_never_falls_back(self):
        with patch.object(bridge.routes, 'discover', return_value={'default': {'label': 'Hermes'}}):
            self.assertFalse(await self.b.attach())
        self.assertEqual(self.events[0], {'type': 'profiles', 'profiles': [{'id': 'default', 'label': 'Hermes'}]})
        self.assertEqual(self.client.calls, [])

    async def test_phone_reply_stays_in_loaded_history_across_refresh(self):
        rows = [dict(role='user', row_id=i, text=f'old {i}') for i in range(30)]
        rows.extend([dict(role='user', display_kind='steer', row_id=31, text='omarcy'),
                     dict(role='assistant', row_id=32, text='Omarchy reply')])
        self.client.responses['session.resume'] = dict(session_id='sample', subscription_id='sub',
            running=False, display_messages=rows)
        with patch.object(bridge.routes, 'discover', return_value={
                'other': dict(session_key='route', session_id='sample', label='Other')}):
            await self.b.attach(preserve_window=True)
            first = self.events[-1]
            rows.extend(dict(role='user', row_id=i, text=f'later {i}') for i in range(33, 65))
            await self.b.attach(preserve_window=True)
            refreshed = self.events[-1]
            self.assertEqual(refreshed['hidden'], first['hidden'])
            self.assertEqual(refreshed['turns'][:len(first['turns'])], first['turns'])
            self.assertEqual(refreshed['turns'][-1]['text'], 'later 64')
            await self.command(op='load_more')
            self.assertEqual(self.events[-1]['turns'] + refreshed['turns'], transcript.normalize_turns(rows))
            rows[:] = [dict(role='user', row_id=99, text='after compression')]
            await self.b.attach(preserve_window=True)
            self.assertEqual(self.events[-1]['turns'][0]['text'], 'after compression')
            self.assertEqual(self.events[-1]['hidden'], 0)

    async def test_resume_watermark_and_original_route(self):
        b = self.b
        self.client.responses.update({'session.resume': dict(session_id='sample', running=True,
            subscription_id='new', replay_epoch='new', last_sequence=12, execution_generation=8,
            display_messages=[], messages=[dict(role='user', text='hidden')])})
        with patch.object(bridge.routes, 'discover', return_value={
                'other': dict(session_key='different', session_id='wrong', label='Other')}):
            self.assertTrue(await b.attach(preserve_window=True))
        self.assertEqual(self.client.calls[0][1]['session_id'], 'sample')
        self.assertEqual(self.events[-1]['turns'], [])
        await self.frame('message.complete', 15, gen=8)
        self.assertTrue(b.running)
        self.assertEqual(b.sequence, 12)
