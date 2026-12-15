"""Clipboard image transfer for the Tern window (CLI) and the host bridge.

The bridge issues a new token on each mount. A paste that outlives a block
cannot land in the next conversation, even if Tern reuses the pane number.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import secrets
import select
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time

from delivery import MAX_IMAGE_BYTES

MIMES = {'image/png': 'png', 'image/jpeg': 'jpg', 'image/webp': 'webp', 'image/gif': 'gif'}
CAPTURE_TIMEOUT_S = 8
RETENTION_S = 24 * 60 * 60
STAGED = re.compile(r'clip-([0-9a-f]{16})-[0-9]+-[0-9a-f]+\.(png|jpg|webp|gif)')
SAVED = re.compile(r'hermes-clip-[0-9a-f]{12}\.(png|jpg|webp|gif)')
NOT_READY = 'Open a Hermes Chat block before pasting an image.'
CHANGED = 'Hermes Chat changed while pasting the image. Try again.'
BAD_IMAGE = 'Clipboard image is empty or exceeds 10 MiB.'


class ClipboardError(Exception):
    """A clipboard failure safe to show in the composer."""


def _ssh(host: str, script: str, *args: str) -> list[str]:
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,254}', host):
        raise ClipboardError('Invalid clipboard SSH host.')
    return ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=3', host,
            shlex.join(['sh', '-ec', script, 'hermes-chat', *args])]


def _run(argv: list[str], *, source=None, timeout: int = 4) -> bytes:
    try:
        return subprocess.run(argv, stdin=source or subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, check=True, timeout=timeout).stdout
    except subprocess.TimeoutExpired as exc:
        raise ClipboardError('Clipboard operation timed out.') from exc
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 7 and argv[0] == 'ssh':
            raise ClipboardError(CHANGED) from exc
        raise ClipboardError('Clipboard SSH transfer failed.' if argv[0] == 'ssh' else 'Cannot read the clipboard.') from exc
    except FileNotFoundError as exc:
        raise ClipboardError(f'Clipboard images require {argv[0]}.') from exc


# An SSH login or a headless daemon may lack the desktop's WAYLAND_DISPLAY.
_DISPLAY = '''
if [ -z "${WAYLAND_DISPLAY:-}" ]; then
    for socket in "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"/wayland-[0-9]*; do
        if [ -S "$socket" ]; then export WAYLAND_DISPLAY="${socket##*/}"; break; fi
    done
fi
exec wl-paste "$@"
'''


def _paste(host: str, *args: str) -> list[str]:
    if host:
        return _ssh(host, _DISPLAY, *args)
    if os.environ.get('WAYLAND_DISPLAY'):
        return ['wl-paste', *args]
    return ['sh', '-ec', _DISPLAY, 'hermes-chat', *args]


def _types(host: str = '') -> list[str]:
    return _run(_paste(host, '--list-types')).decode(errors='replace').lower().splitlines()


def _capture(host: str, mime: str, dest) -> int:
    """Bound the copy while reading, before writing anything oversized to disk."""
    argv = _paste(host, '--type', mime, '--no-newline')
    deadline = time.monotonic() + CAPTURE_TIMEOUT_S
    size = 0
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, start_new_session=True) as proc:
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0 or not select.select([proc.stdout], [], [], left)[0]:
                    raise ClipboardError('Clipboard read timed out.')
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_IMAGE_BYTES:
                    raise ClipboardError(BAD_IMAGE)
                dest.write(chunk)
            if proc.wait(timeout=max(0, deadline - time.monotonic())):
                raise ClipboardError('Cannot read the clipboard image.')
            if not size:
                raise ClipboardError(BAD_IMAGE)
            return size
        except subprocess.TimeoutExpired as exc:
            raise ClipboardError('Clipboard read timed out.') from exc
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def _storage(pane: str) -> tuple[Path, Path]:
    root = Path.home() / '.cache' / 'tern' / 'hermes-clip'
    for directory in (root.parent.parent, root.parent, root, root / pane, root / 'saved'):
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise ClipboardError('Unsafe clipboard cache directory.')
        # Never change the permissions of Tern's own cache or the user's ~/.cache.
        if (directory == root or directory.parent == root) and stat.S_IMODE(info.st_mode) != 0o700:
            directory.chmod(0o700)
    return root / pane, root / 'saved'


def _clean(directory: Path, cutoff: float, current: bool = False) -> None:
    for path in directory.iterdir():
        if not (STAGED.fullmatch(path.name) or SAVED.fullmatch(path.name) or path.name.startswith('.capture-')):
            continue
        try:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and (current or info.st_mtime < cutoff):
                path.unlink()
        except FileNotFoundError:
            continue  # Another pane may have collected the same expired entry.


def _token(pane: str, remote: str) -> str:
    if remote:
        raw = _run(_ssh(remote, '''
cd "$HOME/.cache/tern/hermes-clip/$1"
[ -f .session ] && [ ! -L .session ] || exit 7
head -c 17 .session
''', pane))
    else:
        directory, _ = _storage(pane)
        try:
            fd = os.open(directory / '.session', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as stream:
                raw = stream.read(17)
        except OSError as exc:
            raise ClipboardError(NOT_READY) from exc
    if not raw or not re.fullmatch(rb'[0-9a-f]{16}', raw):
        raise ClipboardError(NOT_READY)
    return raw.decode('ascii')


_UPLOAD = '''
umask 077
base="$HOME/.cache/tern/hermes-clip"
[ ! -L "$HOME/.cache" ] && [ ! -L "$HOME/.cache/tern" ] && [ ! -L "$base" ] && [ ! -L "$base/$1" ] || exit 7
cd "$base/$1"
current() { [ -f .session ] && [ ! -L .session ] && [ "$(cat .session)" = "$2" ]; }
current "$@" || exit 7
tmp=$(mktemp .capture-XXXXXXXXXX)
trap 'rm -f "$tmp"' EXIT
cat > "$tmp"
[ "$(wc -c < "$tmp")" -eq "$3" ] && current "$@" || exit 7
mv "$tmp" "$4"
'''


class Clipboard:
    def __init__(self, pane: str):
        if not re.fullmatch(r'[0-9]{1,32}', pane):
            raise ClipboardError('Invalid pane.')
        self.pane = pane
        self.token = ''

    def prepare(self) -> None:
        self.directory, self.saved = _storage(self.pane)
        cutoff = time.time() - RETENTION_S
        _clean(self.saved, cutoff)
        for directory in self.directory.parent.iterdir():
            if directory.name.isdecimal() and not directory.is_symlink() and directory.is_dir():
                _clean(directory, cutoff, directory == self.directory)
        self.token = secrets.token_hex(8)
        with tempfile.NamedTemporaryFile(dir=self.directory, prefix='.capture-', delete=False) as temp:
            temp.write(self.token.encode('ascii'))
        os.replace(temp.name, self.directory / '.session')

    def receive(self) -> list[Path]:
        if not self.token:
            raise ClipboardError('Clipboard is not prepared.')
        accepted = []
        for path in sorted(self.directory.iterdir()):
            match = STAGED.fullmatch(path.name)
            if not match or match[1] != self.token:
                continue
            try:
                info = path.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                        or not 0 < info.st_size <= MAX_IMAGE_BYTES):
                    continue
                dest = self.saved / f'hermes-clip-{secrets.token_hex(6)}.{match[2]}'
                path.rename(dest)
            except FileNotFoundError:
                continue
            dest.chmod(0o600, follow_symlinks=False)
            accepted.append(dest)
        return accepted

    def capture(self) -> Path:
        """Ctrl+V on the host. Reading a different desktop requires explicit opt-in."""
        host = os.getenv('HERMES_CHAT_CLIPBOARD_HOST', '')
        types = _types(host)
        mime = next((m for m in MIMES if m in types), None)
        if not mime:
            raise ClipboardError('No image in clipboard. Copy a screenshot or image first.')
        return self._transfer(mime, source=host)

    def _transfer(self, mime: str, *, source: str = '', target: str | None = None) -> Path:
        directory, saved = _storage(self.pane)
        token = _token(self.pane, target) if target is not None else None
        ext = MIMES[mime]
        with tempfile.NamedTemporaryFile(dir=saved, prefix='.capture-', delete=False) as stream:
            temp = Path(stream.name)
            try:
                size = _capture(source, mime, stream)
                stream.flush()
                if token is None:
                    return temp.rename(saved / f'hermes-clip-{secrets.token_hex(6)}.{ext}')
                name = f'clip-{token}-{time.time_ns()}-{secrets.token_hex(8)}.{ext}'
                if target:
                    stream.seek(0)
                    _run(_ssh(target, _UPLOAD, self.pane, token, str(size), name), source=stream, timeout=10)
                    return Path(name)
                if _token(self.pane, '') != token:
                    raise ClipboardError(CHANGED)
                return temp.rename(directory / name)
            finally:
                temp.unlink(missing_ok=True)

    def paste(self, mode: str, remote: str) -> str:
        """Window-side paste: native text takes precedence unless explicitly forcing an image."""
        if mode not in ('text', 'paste', 'image'):
            raise ClipboardError('Invalid clipboard mode.')
        types = _types()
        if mode != 'image' and any(t.startswith('text/plain') for t in types):
            return 'text'
        if mode == 'text':
            return 'no_text'
        for mime in MIMES:
            if mime in types:
                self._transfer(mime, target=remote)
                return 'attached'
        return 'no_image'


def main() -> int:
    try:
        if len(sys.argv) != 4:
            raise ClipboardError('Usage: chat_clipboard.py PANE MODE SSH_ALIAS')
        _, pane, mode, host = sys.argv
        status = Clipboard(pane).paste(mode, host)
    except (OSError, ClipboardError) as exc:
        message = str(exc) if isinstance(exc, ClipboardError) else 'Clipboard storage is unavailable.'
        print(json.dumps({'status': 'error', 'message': message}))
        return 1
    print(json.dumps({'status': status}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
