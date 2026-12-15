"""One owner RPC per delivery. A steer is not an idempotent admission."""
from __future__ import annotations

import asyncio
import base64
from hashlib import sha256
import os
import stat
from pathlib import Path
from typing import Any

MAX_IMAGE_BYTES = 10 * 1024 * 1024


class Refused(Exception):
    """No delivery was attempted or the owner explicitly refused it."""


class Unconfirmed(Exception):
    """Do not resubmit: the original may already have reached the agent."""


def _image_payload(image: dict[str, str]) -> str:
    """Do not send a file that has changed since the user saw the preview."""
    try:
        fd = os.open(image['path'], os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise Refused('The attachment is not a regular file.')
            data = stream.read(MAX_IMAGE_BYTES + 1)
    except OSError as exc:
        raise Refused('Cannot read the attached image.') from exc
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise Refused('Image is empty or exceeds 10 MiB.')
    if sha256(data).hexdigest() != image['sha256']:
        raise Refused('The image changed. Remove it and attach it again to review the new version.')
    return base64.b64encode(data).decode('ascii')


async def deliver(rpc, session: dict[str, str], generation: int | None,
                  text: str, images: list[dict[str, str]], request_id: str, *, queue: bool = False) -> dict[str, Any]:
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
    for image in images:
        item = await rpc('image.attach_bytes', **session, filename=Path(image['path']).name,
                         content_base64=await asyncio.to_thread(_image_payload, image))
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
