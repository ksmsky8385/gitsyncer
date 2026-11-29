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


def install_hook(path, hook):
    original = path.read_text() if path.exists() else ''
    lines = original.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.rstrip('\n') == START]
    ends = [i for i, line in enumerate(lines) if line.rstrip('\n') == END]
    block = f'{START}\n{hook}\n{END}\n'
    if not starts and not ends:
        updated = original + ('\n' if original and not original.endswith('\n') else '') + block
    elif len(starts) == len(ends) == 1 and starts[0] < ends[0]:
        updated = ''.join(lines[:starts[0]]) + block + ''.join(lines[ends[0] + 1:])
    else:
        raise Error(f'Invalid gitsyncer startup markers in {path}')
    replace_text(path, original, updated)


def desktop_arg(value):
    quoted = ''.join('\\' + char if char in '\\"$`' else char for char in value)
    return ('"' + quoted + '"').replace('\\', '\\\\').replace('%', '%%')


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
        path = config / 'autostart/gitsyncer.desktop'
        original = path.read_text() if path.exists() else ''
        marker = 'X-Gitsyncer-Startup=true'
        if path.exists() and marker not in original.splitlines():
            raise Error(f'Existing unrelated desktop entry: {path}')
        exec_line = ' '.join(map(desktop_arg, [*command, 'desktop']))
        replace_text(path, original, '[Desktop Entry]\nType=Application\n'
                     f'Name=Gitsyncer updates\nExec={exec_line}\nTerminal=false\n{marker}\n')
        print('Gitsyncer will check for updates at the next desktop login.')
        return

    shell = Path(os.environ.get('SHELL', '')).name
    try:
        parent_shell = Path(os.readlink(f'/proc/{os.getppid()}/exe')).name
    except OSError:
        parent_shell = ''
    if parent_shell in ('bash', 'zsh'):
        shell = parent_shell
    if shell == 'bash':
        login_paths = [home / name for name in ('.bash_profile', '.bash_login', '.profile')]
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
        install_hook(path, hook)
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
    if not sys.stdin.isatty():
        return False
    fd = sys.stdin.fileno()
    settings = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        print('Pull all listed repositories? [Enter/y: pull, n/q/Esc: skip] ',
              end='', file=sys.stderr, flush=True)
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
