"""Exercise both sides of clipboard transfer without accessing a desktop or an SSH account."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import chat_clipboard
from chat_clipboard import Clipboard, ClipboardError
from delivery import MAX_IMAGE_BYTES


class ClipboardTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            'HOME': str(self.home), 'PATH': f'{self.home}:/usr/bin:/bin',
            'WAYLAND_DISPLAY': 'wayland-test', 'TYPES': 'image/png',
        }, clear=True))
        # Run the real staging commands in the same disposable home on either side of SSH.
        self.tool('ssh', '''
            while [ "$1" = -o ]; do shift 2; done
            test "$1" = desktop || exit 255
            exec sh -c "$2"
        ''')
        self.tool('wl-paste', '''
            if [ "$1" = --list-types ]; then echo "$TYPES"; exit 0; fi
            case "${DURING_CAPTURE:-}" in
                partial) printf partial; exit 1 ;;
                block) exec cat "$HOME/blocked" ;;
                rotate) printf 0123456789abcdef > "$HOME/.cache/tern/hermes-clip/42/.session" ;;
            esac
            cat "$HOME/image"
        ''')
        self.image = self.home / 'image'
        self.image.write_bytes(b'\x89PNG\r\n\x1a\n\x00\xffbinary\n')
        self.clipboard = Clipboard('42')
        self.clipboard.prepare()
        self.root = self.home / '.cache/tern/hermes-clip'
        self.pane = self.root / '42'
        self.saved = self.root / 'saved'

    def tool(self, name, script):
        path = self.home / name
        path.write_text('#!/bin/sh\nset -eu\n' + script)
        path.chmod(0o700)

    def paste(self, mode='image', remote='', *, pane='42', error=False):
        result = subprocess.run([sys.executable, '-B', chat_clipboard.__file__, pane, mode, remote],
                                capture_output=True, timeout=5)
        self.assertEqual(result.returncode, int(error), result)
        reply = json.loads(result.stdout)
        if error:
            self.assertEqual(reply['status'], 'error')
            self.assertNotIn(str(self.home), reply['message'])
        return reply['status']

    def stage(self, suffix):
        token = (self.pane / '.session').read_text()
        return self.pane / f'clip-{token}-{suffix}.png'

    def test_text_wins_unless_image_forced(self):
        os.environ['TYPES'] = 'text/plain;charset=utf-8\nimage/png'
        self.assertEqual(self.paste('paste'), 'text')
        self.assertEqual(self.clipboard.receive(), [])
        self.assertEqual(self.paste(), 'attached')
        saved, = self.clipboard.receive()
        self.assertEqual(saved.read_bytes(), self.image.read_bytes())
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        self.assertEqual(self.clipboard.receive(), [])

    def test_upload_and_headless_capture_preserve_binary_and_mime(self):
        os.environ['TYPES'] = 'image/jpeg'
        self.assertEqual(self.paste(remote='desktop'), 'attached')
        received, = self.clipboard.receive()
        os.environ['HERMES_CHAT_CLIPBOARD_HOST'] = 'desktop'
        for saved in (received, self.clipboard.capture()):
            self.assertEqual(saved.suffix, '.jpg')
            self.assertEqual(saved.read_bytes(), self.image.read_bytes())
            self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)

    def test_reused_pane_ignores_late_and_already_staged_images(self):
        earlier = self.stage('1-aa')
        earlier.write_bytes(b'previous session')
        self.clipboard.prepare()
        self.assertFalse(earlier.exists())
        earlier.write_bytes(b'late upload')
        self.assertEqual(self.clipboard.receive(), [])
        self.assertEqual(self.paste(), 'attached')
        received, = self.clipboard.receive()
        self.assertEqual(received.read_bytes(), self.image.read_bytes())

    def test_rotation_during_local_or_remote_capture(self):
        os.environ['DURING_CAPTURE'] = 'rotate'
        for remote in ('', 'desktop'):
            self.clipboard.prepare()
            self.paste(remote=remote, error=True)
            self.assertEqual(list(self.pane.iterdir()), [self.pane / '.session'])
            self.assertEqual(list(self.saved.iterdir()), [])

    def test_reject_links_pipes_empty_and_oversized_files(self):
        self.stage('1-aa').symlink_to(self.image)
        self.stage('2-bb').hardlink_to(self.image)
        os.mkfifo(self.stage('3-cc'))
        self.stage('4-dd').touch()
        with self.stage('5-ee').open('wb') as stream:
            stream.truncate(MAX_IMAGE_BYTES + 1)
        self.assertEqual(self.clipboard.receive(), [])
        self.assertEqual(list(self.saved.iterdir()), [])
        self.assertTrue(self.image.read_bytes())

    def test_invalid_targets_never_fall_back_locally(self):
        self.paste(pane='../42', error=True)
        for host in ('-o', 'not a host;', 'offline'):
            self.paste(remote=host, error=True)
            os.environ['HERMES_CHAT_CLIPBOARD_HOST'] = host
            with self.assertRaises(ClipboardError):
                self.clipboard.capture()
        self.assertEqual(self.clipboard.receive(), [])
        self.assertEqual(list(self.saved.iterdir()), [])

    def test_cleanup_only_removes_expired_plugin_files(self):
        self.root.parent.chmod(0o755)
        old = self.clipboard.capture()
        fresh = self.clipboard.capture()
        unrelated = self.saved / 'notes.txt'
        unrelated.touch()
        then = time.time() - 25 * 3600
        for path in (old, unrelated):
            os.utime(path, (then, then))
        Clipboard('77').prepare()
        self.assertFalse(old.exists())
        self.assertTrue(fresh.is_file() and unrelated.is_file())
        self.assertEqual(stat.S_IMODE(self.root.parent.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(self.saved.stat().st_mode), 0o700)

    def test_symlink_pane_cannot_redirect_writes(self):
        (self.root / '77').symlink_to(self.home)
        with self.assertRaises(ClipboardError):
            Clipboard('77').prepare()
        self.assertFalse((self.home / '.session').exists())

    def test_partial_timeout_empty_and_oversize_never_leave_an_attachment(self):
        os.environ['DURING_CAPTURE'] = 'partial'
        self.paste(error=True)
        os.environ['DURING_CAPTURE'] = 'block'
        os.mkfifo(self.home / 'blocked')
        with patch.object(chat_clipboard, 'CAPTURE_TIMEOUT_S', 0.1):
            with self.assertRaisesRegex(ClipboardError, 'timed out'):
                self.clipboard.capture()
        del os.environ['DURING_CAPTURE']
        for size in (0, MAX_IMAGE_BYTES + 1):
            with self.image.open('wb') as stream:
                stream.truncate(size)
            self.paste(error=True)
        self.assertEqual(self.clipboard.receive(), [])
        self.assertEqual(list(self.saved.iterdir()), [])

    def test_no_image_or_wayland_helper(self):
        os.environ['TYPES'] = 'text/plain'
        self.assertEqual(self.paste(), 'no_image')
        os.environ['TYPES'] = 'image/webp'
        self.assertEqual(self.paste('text'), 'no_text')
        os.environ['PATH'] = str(self.home / 'missing')
        self.paste(error=True)
        self.assertEqual(self.clipboard.receive(), [])
