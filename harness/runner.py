"""Run code in a mount/PID namespace with a mandatory network syscall filter."""
from contextlib import contextmanager
import ctypes
import ctypes.util
from dataclasses import dataclass
import errno
import math
import os
from pathlib import Path
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
from time import monotonic


OUTPUT_LIMIT = 1024 * 1024
VERSION = 'bwrap-seccomp-4'
CPU_LAUNCHER = (
    'import os, signal, sys; '
    'signal.setitimer(signal.ITIMER_PROF, float(sys.argv[1])); '
    'os.execv(sys.argv[2], sys.argv[2:])'
)


@dataclass
class Run:
    status: str
    elapsed_ms: int
    stdout: bytes
    stderr: bytes


class Unavailable(RuntimeError):
    pass


@contextmanager
def program_filter(compile_source):
    library = ctypes.util.find_library('seccomp')
    if not library:
        raise Unavailable('Требуется libseccomp.so.2')
    seccomp = ctypes.CDLL(library, use_errno=True)
    seccomp.seccomp_init.argtypes = [ctypes.c_uint32]
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_release.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    seccomp.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    seccomp.seccomp_export_bpf.argtypes = [ctypes.c_void_p, ctypes.c_int]
    context = seccomp.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
    if not context:
        raise Unavailable('Не удалось создать фильтр libseccomp')
    try:
        blocked = [b'socket', b'socketpair', b'socketcall', b'io_uring_setup', b'unshare', b'setns']
        if not compile_source:
            blocked.extend((b'clone', b'clone3', b'fork', b'vfork'))
        for name in blocked:
            number = seccomp.seccomp_syscall_resolve_name(name)
            if name in (b'socketcall', b'fork', b'vfork') and number < 0:
                continue  # absent on architectures with separate socket syscalls
            if number < 0 or seccomp.seccomp_rule_add(context, 0x00050000 | errno.EPERM, number, 0):
                raise Unavailable(f'Не удалось запретить syscall {name.decode()}')
        with tempfile.TemporaryFile() as program:
            if seccomp.seccomp_export_bpf(context, program.fileno()):
                raise Unavailable('Не удалось экспортировать фильтр libseccomp')
            program.seek(0)
            yield program.fileno()
    finally:
        seccomp.seccomp_release(context)


class Sandbox:
    def __init__(self):
        self.bwrap = shutil.which('bwrap')
        if not self.bwrap:
            raise Unavailable('Требуется bubblewrap (bwrap)')
        self.python_prefix = Path(sys.base_prefix).resolve()
        self.python = Path(sys._base_executable).resolve()
        if not self.python.is_relative_to(self.python_prefix):
            raise Unavailable('Интерпретатор должен находиться внутри префикса Python')
        if not any(self.python_prefix.is_relative_to(Path(root)) for root in ('/usr', '/opt', '/tmp', '/var/tmp')):
            raise Unavailable('Python должен быть установлен в /usr, /opt, /tmp или /var/tmp')
        with tempfile.TemporaryDirectory() as directory:
            probe = self._run(directory, ['/usr/bin/true'], b'', 2, 256)
        if probe.status != 'ok':
            raise Unavailable(probe.stderr.decode('utf-8', errors='replace').strip() or probe.status)

    def run(self, source, language, data, cpu_seconds, memory_mib, *, output_limit=OUTPUT_LIMIT):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / f'main.{language}').write_bytes(source)
            if language == 'py':
                command = [str(self.python), '-I', '-B', '/work/main.py']
            else:
                if not Path('/usr/bin/g++').is_file():
                    raise Unavailable('Для C++ требуется /usr/bin/g++')
                compiled = self._run(directory, ['/usr/bin/g++', '-std=c++17', '-O2', '-pipe',
                                                  '/work/main.cpp', '-o', '/work/main'],
                                     b'', 20, 1024, compile_source=True)
                if compiled.status != 'ok':
                    return Run('compile_error', compiled.elapsed_ms, compiled.stdout, compiled.stderr)
                command = ['/work/main']
            return self._run(directory, command, data, cpu_seconds, memory_mib,
                             output_limit=output_limit)

    def _run(self, directory, command, data, cpu_seconds, memory_mib,
             compile_source=False, output_limit=OUTPUT_LIMIT):
        def limits():
            ceiling = math.ceil(cpu_seconds)
            resource.setrlimit(resource.RLIMIT_CPU, (ceiling, ceiling + 1))
            memory = memory_mib * 1024**2
            resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
            file_limit = 32 * 1024**2 if compile_source else output_limit
            resource.setrlimit(resource.RLIMIT_FSIZE, (file_limit, file_limit))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

        args = [self.bwrap, '--unshare-user', '--unshare-pid', '--unshare-ipc',
                '--unshare-uts', '--new-session', '--die-with-parent',
                '--cap-drop', 'ALL', '--clearenv', '--setenv', 'PATH', '/usr/bin:/bin',
                '--setenv', 'HOME', '/nonexistent', '--setenv', 'LC_ALL', 'C.UTF-8',
                '--dev', '/dev', '--dir', '/tmp', '--chdir', '/work']
        for system_path in ('/usr', '/bin', '/lib', '/lib64'):
            if Path(system_path).exists():
                args.extend(('--ro-bind', system_path, system_path))
        if not self.python_prefix.is_relative_to(Path('/usr')):
            args.extend(('--ro-bind', str(self.python_prefix), str(self.python_prefix),
                         '--setenv', 'LD_LIBRARY_PATH', str(self.python_prefix / 'lib')))
        args.extend(('--bind' if compile_source else '--ro-bind', directory, '/work'))

        if not compile_source:
            # A Linux profiling timer follows exec and counts user plus kernel CPU.
            command = [str(self.python), '-I', '-B', '-c', CPU_LAUNCHER, str(cpu_seconds), *command]
        started = monotonic()
        with (program_filter(compile_source) as filter_fd,
              tempfile.TemporaryFile() as input_file,
              tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr):
            input_file.write(data)
            input_file.seek(0)
            proc = subprocess.Popen([*args, '--seccomp', str(filter_fd), *command],
                                    stdin=input_file, stdout=stdout, stderr=stderr,
                                    start_new_session=True, pass_fds=(filter_fd,), preexec_fn=limits)
            try:
                proc.wait(timeout=cpu_seconds + 0.3)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                status = 'wall_timeout'
            else:
                status = 'ok' if proc.returncode == 0 else 'runtime_error'
                # Bubblewrap preserves its child's signal in the usual shell exit status.
                cpu_signals = (signal.SIGXCPU, signal.SIGPROF)
                if any(proc.returncode in (-number, 128 + number) for number in cpu_signals):
                    status = 'cpu_timeout'
            elapsed = round(1000 * (monotonic() - started))
            stdout.seek(0)
            stderr.seek(0)
            output = stdout.read(output_limit + 1)
            errors = stderr.read(OUTPUT_LIMIT + 1)
        if len(output) >= output_limit or len(errors) >= OUTPUT_LIMIT:
            status = 'output_limit'
        if errors.startswith(b'bwrap:'):
            raise Unavailable(errors.decode('utf-8', errors='replace').strip())
        return Run(status, elapsed, output[:output_limit], errors[:OUTPUT_LIMIT])
