"""Report local Git work when a terminal or GNOME session ends."""
import os
from pathlib import Path
import shlex
import subprocess
import sys

from .cli import Error, git, info, load, registered_path
from .startup import (bash_login_paths, current_shell, desktop_arg, desktop_session,
                      replace_text, terminal_confirm, update_hook)


MARKERS = ('# >>> gitsyncer exitcheck >>>', '# <<< gitsyncer exitcheck <<<')
DESKTOP_MARKER = 'X-Gitsyncer-Exitcheck=true'
APP_ID = 'gitsyncer-exitcheck'
MANAGER = 'org.gnome.SessionManager'
CLIENT = MANAGER + '.ClientPrivate'
MANAGER_PATH = '/org/gnome/SessionManager'


def shell_files():
    home = Path.home()
    zdotdir = Path(os.environ.get('ZDOTDIR') or home).expanduser()
    profiles = bash_login_paths(home)
    profile = next((path for path in profiles if path.exists()), profiles[-1])
    return {'bash': [home / '.bashrc', profile], 'zsh': [zdotdir / '.zshrc']}


def legacy_logout_files():
    home = Path.home()
    zdotdir = Path(os.environ.get('ZDOTDIR') or home).expanduser()
    return {'bash': home / '.bash_logout', 'zsh': zdotdir / '.zlogout'}


def desktop_files(use_defaults=False):
    home = Path.home()
    config = Path(os.environ.get('XDG_CONFIG_HOME') or home / '.config')
    data = Path(os.environ.get('XDG_DATA_HOME') or home / '.local/share')
    if use_defaults:
        config, data = home / '.config', home / '.local/share'
    return (config / 'autostart' / f'{APP_ID}.desktop',
            data / 'applications' / f'{APP_ID}.desktop')


def file_contains(path, marker):
    try:
        return marker in path.read_text().splitlines()
    except (OSError, UnicodeError):
        return False


def enabled():
    if desktop_session():
        return all(file_contains(path, DESKTOP_MARKER) for path in desktop_files())
    return any(all(file_contains(path, marker) for marker in MARKERS)
               for path in shell_files().get(current_shell(), []))


def command(interpreter, entrypoint, *args):
    root = str(Path(__file__).resolve().parent.parent)
    code = (f'import sys; sys.path.insert(0, {root!r}); '
            f'from gitsyncer.exitcheck import {entrypoint}; '
            f'raise SystemExit({entrypoint}(*sys.argv[1:]))')
    return [interpreter, '-c', code, *args]


def enable():
    if desktop_session():
        if 'gnome' not in os.environ.get('XDG_CURRENT_DESKTOP', '').lower().split(':'):
            raise Error('Desktop exit checks require a GNOME session.')
        for interpreter in dict.fromkeys([sys.executable, '/usr/bin/python3']):
            if Path(interpreter).is_file() and subprocess.run(
                [interpreter, '-c', 'from gi.repository import Gio, GLib'],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ).returncode == 0:
                break
        else:
            raise Error('GNOME exit checks require Python GObject (python3-gi).')
        autostart, application = desktop_files()
        sources = [path.read_text() if path.exists() else '' for path in (autostart, application)]
        for path, original in zip((autostart, application), sources):
            if path.is_symlink() or (path.exists() and DESKTOP_MARKER not in original.splitlines()):
                raise Error(f'Existing unrelated desktop entry: {path}')
        invoke = ' '.join(map(desktop_arg, command(interpreter, 'listen')))
        entry = ('[Desktop Entry]\nType=Application\nName=Gitsyncer\n'
                 f'Exec={invoke}\nTerminal=false\n{DESKTOP_MARKER}\n')
        replace_text(application, sources[1], entry + 'NoDisplay=true\n')
        replace_text(autostart, sources[0], entry + 'OnlyShowIn=GNOME;\n')
        print('Gitsyncer exit checks will run after the next GNOME login.')
        return

    shell = current_shell()
    paths = shell_files().get(shell)
    if not paths:
        raise Error('Terminal exit checks support Bash and Zsh.')
    for path in paths:
        invoke = shlex.join(command(sys.executable, 'confirm_terminal_exit', str(path)))
        hook = ('case $- in\n'
                '  *i*)\n'
                '    function exit {\n'
                '      local _gitsyncer_exit_status=$?\n'
                f'      if [ -t 0 ] && [ -t 2 ] && ! {invoke}; then return 0; fi\n'
                '      if [ "$#" -eq 0 ]; then builtin exit "$_gitsyncer_exit_status"; fi\n'
                '      builtin exit "$@"\n'
                '    } ;;\n'
                'esac')
        update_hook(path, hook, markers=MARKERS)
    update_hook(legacy_logout_files()[shell], markers=MARKERS)
    print(f'Gitsyncer exit confirmation enabled for new {shell} sessions.')


def disable():
    home = Path.home()
    shell_paths = [home / '.bashrc', *bash_login_paths(home), *shell_files()['zsh'],
                   home / '.zshrc', *legacy_logout_files().values(), home / '.zlogout']
    failures = []
    for path in dict.fromkeys(shell_paths):
        try:
            update_hook(path, markers=MARKERS)
        except (Error, OSError, UnicodeError) as exc:
            failures.append(f'{path}: {exc}')
    for path in dict.fromkeys([*desktop_files(), *desktop_files(use_defaults=True)]):
        try:
            if path.exists() and DESKTOP_MARKER in path.read_text().splitlines():
                path.unlink(missing_ok=True)
        except (OSError, UnicodeError) as exc:
            failures.append(f'{path}: {exc}')
    if failures:
        raise Error('Could not fully disable exit checks:\n' + '\n'.join(failures))
    print('Gitsyncer exit checks are disabled.')


def print_pending():
    os.environ.update(GIT_NO_LAZY_FETCH='1', GIT_ALLOW_PROTOCOL='', GIT_OPTIONAL_LOCKS='0')
    try:
        repos = load()
    except (Error, OSError):
        return
    for name, value in sorted(repos.items()):
        try:
            path = registered_path(value)
            state = info(path)
            notes = []
            if state['ahead']:
                notes.append(f"{state['ahead']} unpushed commit(s)")
            if state['dirty']:
                notes.append('uncommitted changes')
            if state['branch'] and state['ahead'] is None and git(path, 'remote').stdout.strip():
                if git(path, 'rev-parse', '--verify', 'HEAD', check=False).returncode == 0:
                    notes.append('push status unknown (no local upstream comparison)')
            if notes:
                label = ''.join(char if char.isprintable() else '?' for char in name)
                print(f'{label}: {", ".join(notes)}', flush=True)
        except (Error, OSError):
            continue


def terminal_notice():
    try:
        result = subprocess.run(command(sys.executable, 'print_pending'), text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5)
        if result.stdout:
            print(f'\nGitsyncer exit check (local Git state):\n{result.stdout}', file=sys.stderr)
            input('Press Enter to finish exiting. ')
    except (OSError, EOFError, KeyboardInterrupt, subprocess.TimeoutExpired):
        return


def confirm_terminal_exit(path):
    if not all(file_contains(Path(path), marker) for marker in MARKERS):
        return 0
    try:
        result = subprocess.run(command(sys.executable, 'print_pending'), text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5)
        if result.stdout:
            print(f'\nGitsyncer exit check (local Git state):\n{result.stdout}', file=sys.stderr)
    except (OSError, subprocess.TimeoutExpired):
        print('\nGitsyncer could not finish checking local Git state.', file=sys.stderr)
    except KeyboardInterrupt:
        return 1
    return 0 if terminal_confirm('Exit this shell? [Enter/y: exit, n/q/Esc: stay] ') else 1


def listen():
    from gi.repository import Gio, GLib

    if not enabled():
        return
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        client_path, = bus.call_sync(
            MANAGER, MANAGER_PATH, MANAGER, 'RegisterClient',
            GLib.Variant('(ss)', (APP_ID, os.environ.get('DESKTOP_AUTOSTART_ID', ''))),
            GLib.VariantType.new('(o)'), Gio.DBusCallFlags.NONE, 2000, None,
        ).unpack()
    except GLib.Error:
        return

    loop = GLib.MainLoop()

    def on_signal(connection, sender, path, interface, signal, parameters, _):
        if signal == 'Stop':
            loop.quit()
            return
        if signal not in ('QueryEndSession', 'EndSession'):
            return
        reason = ''
        if signal == 'QueryEndSession' and not parameters.unpack()[0] & 1 and enabled():
            try:
                output = subprocess.check_output(command(sys.executable, 'print_pending'),
                                                 stderr=subprocess.DEVNULL, timeout=0.6)
            except subprocess.TimeoutExpired as exc:
                output = exc.stdout or b''
                output = output[:output.rfind(b'\n') + 1]
            except (OSError, subprocess.CalledProcessError):
                output = b''
            if output.strip():
                lines = output.decode(errors='replace').splitlines()
                reason = '\n'.join(lines[:5])
                if len(lines) > 5:
                    reason += f'\n… and {len(lines) - 5} more'
        connection.call(sender, path, interface, 'EndSessionResponse',
                        GLib.Variant('(bs)', (not reason, reason)), None,
                        Gio.DBusCallFlags.NONE, 500, None, None, None)

    def stop_if_disabled():
        if enabled():
            return GLib.SOURCE_CONTINUE
        loop.quit()
        return GLib.SOURCE_REMOVE

    bus.signal_subscribe(MANAGER, CLIENT, None, client_path, None,
                         Gio.DBusSignalFlags.NONE, on_signal, None)
    GLib.timeout_add_seconds(2, stop_if_disabled)
    loop.run()
