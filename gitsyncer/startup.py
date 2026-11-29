"""Install and run one-shot startup notices."""
from html import escape
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import termios
import tty

from .cli import Error, ensure_ready, git, load, pull_one, registered_path, remote_tip


START = '# >>> gitsyncer startup >>>'
END = '# <<< gitsyncer startup <<<'
CREATED = '# This file was created by gitsyncer setup.'
DESKTOP_MARKER = 'X-Gitsyncer-Startup=true'


def desktop_session():
    if (os.environ.get('TERMUX_VERSION') or os.environ.get('WSL_DISTRO_NAME')
            or os.environ.get('WSL_INTEROP') or 'microsoft' in os.uname().release.lower()):
        return False
    session = os.environ.get('XDG_SESSION_TYPE')
    return session in ('x11', 'wayland') or bool(
        os.environ.get('XDG_CURRENT_DESKTOP')
        and (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'))
    )


def replace_text(path, original, updated):
    if original == updated:
        return
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(updated)
            stream.flush()
            temporary.chmod(mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def update_hook(path, hook=None, *, markers=(START, END)):
    start_marker, end_marker = markers
    exists = path.exists()
    original = ''
    if exists:
        with path.open(newline='') as stream:
            original = stream.read()
    lines = original.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.rstrip('\r\n') == start_marker]
    ends = [i for i, line in enumerate(lines) if line.rstrip('\r\n') == end_marker]
    if not starts and not ends:
        if hook is None:
            return
        owner = '' if exists or path.is_symlink() else CREATED + '\n'
        block = f'{start_marker}\n{owner}{hook}\n{end_marker}\n'
        updated = original + ('\n' if original and not original.endswith('\n') else '') + block
    elif len(starts) == len(ends) == 1 and starts[0] < ends[0]:
        start, end = starts[0], ends[0]
        created = start + 1 < end and lines[start + 1].rstrip('\r\n') == CREATED
        block = ''
        if hook is not None:
            owner = CREATED + '\n' if created else ''
            block = f'{start_marker}\n{owner}{hook}\n{end_marker}\n'
        updated = ''.join(lines[:start]) + block + ''.join(lines[end + 1:])
        if hook is None and created and not updated and not path.is_symlink():
            path.unlink(missing_ok=True)
            return
    else:
        raise Error(f'Invalid gitsyncer hook markers in {path}')
    replace_text(path, original, updated)


def desktop_entry(config):
    return config / 'autostart/gitsyncer.desktop'


def bash_login_paths(home):
    return [home / name for name in ('.bash_profile', '.bash_login', '.profile')]


def disable_setup():
    home = Path.home()
    config = Path(os.environ.get('XDG_CONFIG_HOME') or home / '.config')
    zdotdir = Path(os.environ.get('ZDOTDIR') or home).expanduser()
    desktop_paths = dict.fromkeys([desktop_entry(config), desktop_entry(home / '.config')])
    shell_paths = dict.fromkeys([home / '.bashrc', *bash_login_paths(home),
                                 zdotdir / '.zshrc', home / '.zshrc'])
    failures = []
    for path in desktop_paths:
        try:
            if path.exists() and DESKTOP_MARKER in path.read_text().splitlines():
                path.unlink(missing_ok=True)
        except (OSError, UnicodeError) as exc:
            failures.append(f'{path}: {exc}')
    for path in shell_paths:
        try:
            update_hook(path)
        except (Error, OSError, UnicodeError) as exc:
            failures.append(str(exc))
    if failures:
        raise Error('Could not fully disable startup checks:\n' + '\n'.join(failures))
    print('Gitsyncer startup checks are disabled.')


def desktop_arg(value):
    quoted = ''.join('\\' + char if char in '\\"$`' else char for char in value)
    return ('"' + quoted + '"').replace('\\', '\\\\').replace('%', '%%')


def current_shell():
    try:
        parent_shell = Path(os.readlink(f'/proc/{os.getppid()}/exe')).name
    except OSError:
        parent_shell = ''
    if parent_shell in ('bash', 'zsh'):
        return parent_shell
    return Path(os.environ.get('SHELL', '')).name


def setup():
    # Start with the same interpreter and package location as this installation.
    package_root = str(Path(__file__).resolve().parent.parent)
    command = [sys.executable, '-c', (
        f'import sys; sys.path.insert(0, {package_root!r}); '
        'from gitsyncer.startup import run; run(sys.argv[1])'
    )]
    home = Path.home()
    if desktop_session():
        if not (shutil.which('zenity') or shutil.which('notify-send')):
            raise Error('Desktop startup requires zenity or notify-send.')
        config = Path(os.environ.get('XDG_CONFIG_HOME') or home / '.config')
        path = desktop_entry(config)
        original = path.read_text() if path.exists() else ''
        if path.exists() and DESKTOP_MARKER not in original.splitlines():
            raise Error(f'Existing unrelated desktop entry: {path}')
        exec_line = ' '.join(map(desktop_arg, [*command, 'desktop']))
        replace_text(path, original, '[Desktop Entry]\nType=Application\n'
                     f'Name=Gitsyncer updates\nExec={exec_line}\nTerminal=false\n{DESKTOP_MARKER}\n')
        print('Gitsyncer will check for updates at the next desktop login.')
        return

    shell = current_shell()
    if shell == 'bash':
        login_paths = bash_login_paths(home)
        paths = [home / '.bashrc', next((p for p in login_paths if p.exists()), login_paths[-1])]
    elif shell == 'zsh':
        paths = [Path(os.environ.get('ZDOTDIR') or home).expanduser() / '.zshrc']
    else:
        raise Error('Terminal startup setup supports Bash and Zsh.')

    invoke = shlex.join([*command, 'terminal'])
    hook = ('case $- in\n'
            '  *i*) if [ -t 0 ] && [ -t 2 ] && [ -z "${GITSYNCER_STARTUP_DONE:-}" ]; then\n'
            '    export GITSYNCER_STARTUP_DONE=1\n'
            f'    {invoke} || :\n'
            '  fi ;;\n'
            'esac')
    for path in paths:
        update_hook(path, hook)
    print('Gitsyncer will check for updates in new interactive terminal sessions.')


def pull_available(path):
    state = ensure_ready(path)
    if state['dirty']:
        return False
    oid = remote_tip(path, state)
    if oid is None:
        return False
    head = git(path, 'rev-parse', 'HEAD').stdout.strip()
    return head != oid and git(path, 'merge-base', '--is-ancestor', head, oid, check=False).returncode == 0


def notify(message):
    try:
        subprocess.run(['notify-send', '--', 'Gitsyncer', escape(message)], timeout=5,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


def confirm_pull(mode, message):
    if mode == 'desktop':
        if shutil.which('zenity'):
            try:
                dialog = subprocess.run(
                    ['zenity', '--question', '--title=Gitsyncer',
                     f'--text={message}\n\nPull all listed repositories?', '--no-markup',
                     '--ok-label=Pull all', '--cancel-label=Close', '--default-cancel'],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600,
                )
                return dialog.returncode == 0
            except subprocess.TimeoutExpired:
                return False
            except OSError:
                pass
        notify(message)
        return False

    print(f'\nGitsyncer: {message}', file=sys.stderr)
    return terminal_confirm('Pull all listed repositories? [Enter/y: pull, n/q/Esc: skip] ')


def terminal_confirm(prompt):
    if not sys.stdin.isatty():
        return False
    fd = sys.stdin.fileno()
    settings = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        print(prompt, end='', file=sys.stderr, flush=True)
        while True:
            key = os.read(fd, 1).lower()
            if key in (b'\n', b'\r', b'y'):
                return True
            if key in (b'n', b'q', b'\x1b', b'\x04', b''):
                return False
    except KeyboardInterrupt:
        return False
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, settings)
        print(file=sys.stderr)


def run(mode):
    if mode == 'terminal' and desktop_session():
        return
    try:
        repos = load()
    except (Error, OSError):
        return
    available = []
    for name, value in sorted(repos.items()):
        try:
            path = registered_path(value)
            if pull_available(path):
                label = ''.join(char if char.isprintable() else '?' for char in name)
                available.append((path, label))
        except (Error, OSError, subprocess.TimeoutExpired):
            continue
    if not available:
        return
    labels = ', '.join(label for _, label in available)
    message = f'Pull available ({len(available)}): {labels}'
    if not confirm_pull(mode, message):
        return
    failures = []
    desktop = mode == 'desktop'
    for path, label in available:
        try:
            if not desktop:
                print(f'\n=== {label} ===', flush=True)
            pull_one(registered_path(path), noninteractive=desktop)
        except (Error, OSError, subprocess.TimeoutExpired) as exc:
            failures.append(label)
            if not desktop:
                print(f'Pull failed [{label}]: {exc}', file=sys.stderr)
        except KeyboardInterrupt:
            return
    if desktop:
        summary = f'Pull completed ({len(available) - len(failures)}/{len(available)}).'
        if failures:
            summary += ' Failed: ' + ', '.join(failures)
        notify(summary)
