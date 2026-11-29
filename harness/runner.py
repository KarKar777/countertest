"""Run code in an isolated sandbox.

Linux: mount/PID namespace (bubblewrap) with a mandatory network syscall filter.
macOS: Seatbelt profile (sandbox-exec) without network, fork or writes outside /work,
plus CPU rlimits/ITIMER_PROF and a physical-footprint memory monitor.
Set HACK_SANDBOX=linux|macos to force a backend."""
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
import time
from time import monotonic


OUTPUT_LIMIT = 1024 * 1024
LINUX_VERSION = 'bwrap-seccomp-7'
CXX_STANDARD = os.environ.get('HACK_CXX_STANDARD', 'c++17')
if CXX_STANDARD not in ('c++17', 'c++20'):
    raise ValueError('HACK_CXX_STANDARD: ожидается c++17 или c++20')
CXX_FLAGS = ('-std=' + CXX_STANDARD, '-O2', '-pipe', '-fmax-errors=3')
PREFERRED_GCC = (13, 12, 11, 14)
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


BINARY_CACHE = Path(tempfile.gettempdir()) / 'harness-binaries'


def _binary_key(source, tag):
    import hashlib
    return hashlib.sha256(tag.encode() + b'\0' + '|'.join(CXX_FLAGS).encode() + b'\0' + source).hexdigest()


def cached_binary(source, tag, target):
    """Copy a previously compiled binary for exactly this source and compiler; Run or None."""
    cached = BINARY_CACHE / _binary_key(source, tag)
    if not cached.is_file():
        return None
    shutil.copy2(cached, target)
    return Run('ok', 0, b'', b'')


def store_binary(source, tag, built):
    try:
        BINARY_CACHE.mkdir(parents=True, exist_ok=True)
        staged = BINARY_CACHE / f'.{os.getpid()}-{_binary_key(source, tag)}'
        shutil.copy2(built, staged)
        staged.replace(BINARY_CACHE / _binary_key(source, tag))
    except OSError:
        pass                     # the cache is an optimisation only


class LinuxSandbox:
    version = LINUX_VERSION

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

    def prepare(self, directory, source, language, memory_mib):
        path = Path(directory)
        (path / f'solution.{language}').write_bytes(source)
        if language == 'py':
            command = ['/usr/bin/python3', '-B', 'solution.py']
        else:
            if not Path('/usr/bin/g++').is_file():
                raise Unavailable('Для C++ требуется /usr/bin/g++')
            tag = f'{LINUX_VERSION}-g++-{Path("/usr/bin/g++").stat().st_mtime_ns}'
            compiled = cached_binary(source, tag, path / 'program')
            if compiled is None:
                compiled = self._run(directory, ['/usr/bin/g++', *CXX_FLAGS,
                                                  'solution.cpp', '-o', 'program'],
                                     b'', 20, 1024, compile_source=True)
                if (compiled.status == 'compile_error' and b'__builtin_clzg' in compiled.stderr
                        and b'has signed type' in compiled.stderr and b'__bit_width' in compiled.stderr):
                    compiled = self._run(directory, ['/usr/bin/g++', *CXX_FLAGS,
                                                      '-D_GLIBCXX_DO_NOT_USE_BUILTIN_TRAITS',
                                                      'solution.cpp', '-o', 'program'],
                                         b'', 20, 1024, compile_source=True)
                if compiled.status == 'ok':
                    store_binary(source, tag, path / 'program')
            if compiled.status != 'ok':
                return Run('compile_error', compiled.elapsed_ms, compiled.stdout, compiled.stderr)
            command = ['./program']
        return command

    def run(self, source, language, data, cpu_seconds, memory_mib, *, output_limit=OUTPUT_LIMIT):
        with tempfile.TemporaryDirectory() as directory:
            command = self.prepare(directory, source, language, memory_mib)
            if isinstance(command, Run):
                return command
            return self._run(directory, command, data, cpu_seconds, memory_mib, output_limit=output_limit)

    def _run(self, directory, command, data, cpu_seconds, memory_mib,
             compile_source=False, output_limit=OUTPUT_LIMIT):
        # Sandbox processes have their own process groups. Only launch a run if its
        # full wall-time allowance fits before the closed-stage supervisor stops search.
        deadline = float(os.environ.get('HARNESS_SEARCH_DEADLINE', 'inf'))
        if monotonic() + cpu_seconds + 3 >= deadline:
            return Run('wall_timeout', 0, b'', b'Insufficient search time remaining')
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
                '--setenv', 'HOME', '/nonexistent', '--setenv', 'LANG', 'C.UTF-8',
                '--setenv', 'PYTHONINTMAXSTRDIGITS', '0',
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


def _sb_string(path):
    return '"' + str(path).replace('\\', '\\\\').replace('"', '\\"') + '"'


def find_mac_compiler():
    """Prefer GNU g++ (same compiler family as the judge), fall back to Apple clang++."""
    override = os.environ.get('HACK_CXX')
    if override:
        path = shutil.which(override)
        if not path:
            raise Unavailable(f'HACK_CXX не найден: {override}')
        return Path(path).resolve(), 'clang' if 'clang' in Path(path).name else 'gcc'
    found = []
    for directory in ('/opt/homebrew/bin', '/usr/local/bin'):
        for candidate in Path(directory).glob('g++-[0-9]*'):
            suffix = candidate.name.split('-', 1)[1]
            if suffix.isdigit():
                found.append((int(suffix), candidate))
    if found:
        # GCC 13 is the Ubuntu 24.04 system compiler; GCC 14+ rejects some libstdc++
        # internals on signed types (e.g. std::__bit_width) that older judges accept.
        rank = {major: index for index, major in enumerate(PREFERRED_GCC)}
        major, path = min(found, key=lambda item: (rank.get(item[0], len(rank)), -item[0]))
        return path.resolve(), f'gcc-{major}'
    if Path('/usr/bin/clang++').exists():
        return Path('/usr/bin/clang++'), 'clang'
    raise Unavailable('Для C++ требуется g++ (brew install gcc) или Xcode Command Line Tools')


def macho_static_size(path):
    """Total vmsize of loadable 64-bit Mach-O segments (code, data, bss).

    Linux counts these in RLIMIT_AS at exec time, so an oversized static array
    fails there even if its pages are never touched."""
    import struct
    data = Path(path).read_bytes()
    if len(data) < 32 or struct.unpack_from('<I', data)[0] != 0xfeedfacf:
        return 0
    ncmds = struct.unpack_from('<I', data, 16)[0]
    offset, total = 32, 0
    for _ in range(ncmds):
        cmd, size = struct.unpack_from('<II', data, offset)
        if cmd == 0x19:  # LC_SEGMENT_64
            name = data[offset + 8:offset + 24].rstrip(b'\0')
            vmsize = struct.unpack_from('<Q', data, offset + 32)[0]
            if name != b'__PAGEZERO':
                total += vmsize
        offset += size
    return total


class _RusageInfo(ctypes.Structure):
    _fields_ = [('uuid', ctypes.c_uint8 * 16)] + [(name, ctypes.c_uint64) for name in (
        'user_time', 'system_time', 'pkg_idle_wkups', 'interrupt_wkups', 'pageins',
        'wired_size', 'resident_size', 'phys_footprint', 'start', 'exit')]


class MacSandbox:
    POLL_SECONDS = 0.005
    WALL_MARGIN = 1.0  # sandbox-exec, dyld and the first-exec malware scan are slower than bwrap

    def __init__(self):
        self.sandbox_exec = '/usr/bin/sandbox-exec'
        if not Path(self.sandbox_exec).is_file():
            raise Unavailable('Требуется /usr/bin/sandbox-exec')
        self.python = Path(sys._base_executable).resolve()
        self.python_prefix = Path(sys.base_prefix).resolve()
        self.compat = Path(__file__).resolve().parent / 'compat'
        self._compiler = None
        libproc = ctypes.util.find_library('proc') or '/usr/lib/libproc.dylib'
        self.libproc = ctypes.CDLL(libproc, use_errno=True)
        self.libproc.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.POINTER(_RusageInfo)]
        with tempfile.TemporaryDirectory() as directory:
            probe = self._run(directory, ['/usr/bin/true'], b'', 2, 256)
        if probe.status != 'ok':
            raise Unavailable(probe.stderr.decode('utf-8', errors='replace').strip() or probe.status)

    @property
    def version(self):
        return mac_version()

    def compiler(self):
        if self._compiler is None:
            self._compiler = find_mac_compiler()
        return self._compiler

    def prepare(self, directory, source, language, memory_mib):
        path = Path(directory).resolve()
        (path / f'solution.{language}').write_bytes(source)
        if language == 'py':
            command = [str(self.python), '-B', 'solution.py']
        else:
            compiler, family = self.compiler()
            extra = ['-isystem', str(self.compat), '-Wno-everything'] if family == 'clang' else []
            tag = f'mac-{compiler}-{self.version}'
            compiled = cached_binary(source, tag, path / 'program')
            if compiled is None:
                compiled = self._run(str(path), [str(compiler), *CXX_FLAGS,
                                                 *extra, 'solution.cpp', '-o', 'program'],
                                     b'', 20, 1024, compile_source=True)
                if compiled.status == 'ok':
                    store_binary(source, tag, path / 'program')
            if compiled.status != 'ok':
                return Run('compile_error', compiled.elapsed_ms, compiled.stdout, compiled.stderr)
            command = ['./program']
            if macho_static_size(path / 'program') > memory_mib * 1024**2:
                return Run('memory_limit', compiled.elapsed_ms, b'',
                           f'[harness] статические данные больше {memory_mib} МиБ'.encode())
        return command

    def run(self, source, language, data, cpu_seconds, memory_mib, *, output_limit=OUTPUT_LIMIT):
        with tempfile.TemporaryDirectory() as directory:
            command = self.prepare(directory, source, language, memory_mib)
            if isinstance(command, Run):
                return command
            return self._run(directory, command, data, cpu_seconds, memory_mib, output_limit=output_limit)

    def _profile(self, work, compile_source):
        readable = {self.python_prefix, self.compat, work}
        if compile_source:
            readable.add(self.compiler()[0].parent.parent)
        rules = ['(version 1)', '(allow default)', '(deny network*)',
                 '(deny file-read* (subpath "/Users") (subpath "/Volumes"))',
                 '(allow file-read* ' + ' '.join(f'(subpath {_sb_string(p)})' for p in sorted(readable)) + ')',
                 '(deny file-write*)',
                 f'(allow file-write* (subpath {_sb_string(work)}) (literal "/dev/null") (literal "/dev/dtracehelper"))']
        if not compile_source:
            rules.append('(deny process-fork)')
        return '\n'.join(rules)

    def _footprint(self, pid):
        info = _RusageInfo()
        if self.libproc.proc_pid_rusage(pid, 0, ctypes.byref(info)) != 0:
            return 0
        return info.phys_footprint

    def _run(self, directory, command, data, cpu_seconds, memory_mib,
             compile_source=False, output_limit=OUTPUT_LIMIT):
        # Sandbox processes have their own process groups. Only launch a run if its
        # full wall-time allowance fits before the closed-stage supervisor stops search.
        deadline = float(os.environ.get('HARNESS_SEARCH_DEADLINE', 'inf'))
        if monotonic() + cpu_seconds + 3 >= deadline:
            return Run('wall_timeout', 0, b'', b'Insufficient search time remaining')
        work = Path(directory).resolve()
        memory = memory_mib * 1024**2

        def limits():
            ceiling = math.ceil(cpu_seconds)
            resource.setrlimit(resource.RLIMIT_CPU, (ceiling, ceiling + 1))
            file_limit = 32 * 1024**2 if compile_source else output_limit
            resource.setrlimit(resource.RLIMIT_FSIZE, (file_limit, file_limit))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

        environment = {'PATH': '/usr/bin:/bin', 'HOME': '/nonexistent', 'LANG': 'C.UTF-8', 'PYTHONINTMAXSTRDIGITS': '0'}
        if compile_source:
            (work / '.tmp').mkdir(exist_ok=True)
            environment['TMPDIR'] = str(work / '.tmp')
            environment['xcrun_db'] = str(work / '.tmp' / 'xcrun_db')  # keep xcrun's cache inside /work
        else:
            command = [str(self.python), '-I', '-B', '-c', CPU_LAUNCHER, str(cpu_seconds), *command]
        args = [self.sandbox_exec, '-p', self._profile(work, compile_source), *command]
        started = monotonic()
        with (tempfile.TemporaryFile() as input_file,
              tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr):
            input_file.write(data)
            input_file.seek(0)
            proc = subprocess.Popen(args, stdin=input_file, stdout=stdout, stderr=stderr, cwd=work,
                                    env=environment, start_new_session=True, preexec_fn=limits)
            deadline = started + cpu_seconds + self.WALL_MARGIN
            status, peak, killed = None, 0, None
            while True:
                pid, wait_status, usage = os.wait4(proc.pid, os.WNOHANG)
                if pid:
                    proc.returncode = os.waitstatus_to_exitcode(wait_status)
                    peak = max(peak, usage.ru_maxrss)  # bytes on macOS
                    break
                if not compile_source:
                    peak = max(peak, self._footprint(proc.pid))
                    if peak > memory and killed is None:
                        killed = 'memory'
                        os.killpg(proc.pid, signal.SIGKILL)
                if monotonic() > deadline and killed is None:
                    killed = 'wall'
                    os.killpg(proc.pid, signal.SIGKILL)
                time.sleep(self.POLL_SECONDS)
            if killed == 'wall':
                status = 'wall_timeout'
            elif killed == 'memory' or (not compile_source and peak > memory):
                # Linux enforces RLIMIT_AS: the allocation fails and the program crashes.
                status = 'memory_limit'
            else:
                status = 'ok' if proc.returncode == 0 else 'runtime_error'
                cpu_signals = (signal.SIGXCPU, signal.SIGPROF)
                if any(proc.returncode in (-number, 128 + number) for number in cpu_signals):
                    status = 'cpu_timeout'
            elapsed = round(1000 * (monotonic() - started))
            stdout.seek(0)
            stderr.seek(0)
            output = stdout.read(output_limit + 1)
            errors = stderr.read(OUTPUT_LIMIT + 1)
        if killed == 'memory':
            errors += f'\n[harness] превышен лимит памяти {memory_mib} МиБ'.encode()
        if len(output) >= output_limit or len(errors) >= OUTPUT_LIMIT:
            status = 'output_limit'
        if errors.startswith(b'sandbox-exec:'):
            raise Unavailable(errors.decode('utf-8', errors='replace').strip())
        return Run(status, elapsed, output[:output_limit], errors[:OUTPUT_LIMIT])


def backend():
    choice = os.environ.get('HACK_SANDBOX')
    if choice in ('linux', 'macos'):
        return choice
    return 'macos' if sys.platform == 'darwin' else 'linux'


def mac_version():
    try:
        family = find_mac_compiler()[1]
    except Unavailable:
        family = 'nocxx'
    if family == 'clang':
        return 'macos-seatbelt-3+clang-compat2'
    return f'macos-seatbelt-3+{family}'


def Sandbox():
    return MacSandbox() if backend() == 'macos' else LinuxSandbox()


VERSION = mac_version() if backend() == 'macos' else LINUX_VERSION

if CXX_STANDARD != 'c++17':
    VERSION += '+' + CXX_STANDARD
