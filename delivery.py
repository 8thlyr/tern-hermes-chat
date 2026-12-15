"""One owner RPC per delivery. A steer is not an idempotent admission."""
from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

MAX_IMAGE_BYTES = 10 * 1024 * 1024


class Refused(Exception):
    """No delivery was attempted or the owner explicitly refused it."""


class Unconfirmed(Exception):
    """Do not resubmit: the original may already have reached the agent."""


async def deliver(rpc, session: dict[str, str], generation: int | None,
                  text: str, images: list[str], request_id: str, *, queue: bool = False) -> dict[str, Any]:
    if not text and not images:
        raise Refused('Empty message.')
    if generation is not None and not images and not queue:
        result = await rpc('session.steer', **session, execution_generation=generation, text=text)
        if result.get('voice_stopped'):
            return {'status': 'voice stopped'}
        if result.get('status') == 'rejected' and result.get('delivered') is False:
            raise Refused('Turn ended. Review and send as a new message.')
        if result.get('status') not in ('queued', 'steered', 'accepted'):
            raise Unconfirmed
        # The owner uses queued for a generation-bound steer, including before agent adoption.
        return {'status': 'steered', 'generation': generation}

    attachments = []
    for path in images:
        try:
            with Path(path).open('rb') as stream:
                data = stream.read(MAX_IMAGE_BYTES + 1)
        except OSError as exc:
            raise Refused('Cannot read the attached image.') from exc
        if not data or len(data) > MAX_IMAGE_BYTES:
            raise Refused('Image is empty or exceeds 10 MB.')
        item = await rpc('image.attach_bytes', **session, filename=Path(path).name,
                         content_base64=base64.b64encode(data).decode('ascii'))
        attachments.append({'path': item['path'], 'mime': item['mime']})
    # Null means no media. The owner rejects [] and omission can inherit staged uploads.
    submit = dict(session, text=text, submission_id=request_id, attachments=attachments or None)
    if queue:
        # The owner's busy path holds a queued submission for the next turn untouched,
        # instead of treating a settle race as permission to steer or interrupt.
        submit['queued'] = True
    result = await rpc('prompt.submit', **submit)
    if result.get('voice_stopped'):
        return {'status': 'voice stopped'}
    status = result.get('status')
    if status not in ('queued', 'started', 'terminal') or not result.get('admission_id'):
        raise Unconfirmed
    if status == 'terminal' and result.get('outcome') != 'completed':
        raise Unconfirmed
    return {'status': status, 'admission_id': result['admission_id']}
