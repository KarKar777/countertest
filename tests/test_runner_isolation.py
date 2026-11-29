import sys
import unittest

from harness.runner import Sandbox, Unavailable


class IsolationTest(unittest.TestCase):
    def setUp(self):
        try:
            self.sandbox = Sandbox()
        except Unavailable as error:
            self.skipTest(str(error))

    def run_py(self, source, memory=256):
        return self.sandbox.run(source.encode(), 'py', b'', 1, memory)

    def test_network_fork_and_writes_are_blocked(self):
        probes = {
            'network': "import socket\nsocket.create_connection(('1.1.1.1', 80), timeout=2)",
            'fork': 'import os\nos.fork()',
            'write': "open('/usr/harness-escape-probe', 'w').write('x')",
        }
        for name, source in probes.items():
            with self.subTest(name=name):
                self.assertEqual(self.run_py(source).status, 'runtime_error')

    def test_memory_limit_is_enforced(self):
        self.assertEqual(self.run_py('x = bytearray(400 * 1024 * 1024)\nprint(len(x))').status,
                         'memory_limit' if sys.platform == 'darwin' else 'runtime_error')
        self.assertEqual(self.run_py('x = bytearray(32 * 1024 * 1024)\nprint(len(x))').status, 'ok')

    @unittest.skipUnless(sys.platform == 'darwin', 'Mach-O check is macOS-specific')
    def test_oversized_static_array_fails_like_rlimit_as(self):
        result = self.sandbox.run(b'int a[200000000];int main(){a[5]=1;return a[5]-1;}',
                                  'cpp', b'', 1, 256)
        self.assertEqual(result.status, 'memory_limit')

    def test_judge_python_environment(self):
        result = self.run_py('import os, sys; print(os.getenv("LANG"), sys.dont_write_bytecode, '
                             'sys.argv, len(str(int("9"*5000))))')
        self.assertEqual((result.status, result.stdout), ('ok', b"C.UTF-8 True ['solution.py'] 5000\n"))

    def test_cpp_requires_cpp17(self):
        source = (b'#include <cstdio>\nstruct P { int a; int b; };\n'
                  b'int main(){ P p(1, 2); std::printf("%d", p.a + p.b); }')
        result = self.sandbox.run(source, 'cpp', b'', 1, 256)
        self.assertEqual(result.status, 'compile_error')


if __name__ == '__main__':
    unittest.main()
