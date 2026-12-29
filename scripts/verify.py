"""One-command local and CI verification gate for gemini-subagent-win.

Runs 4 checks in order and exits 0 only if all pass:
1. Repository hygiene (UTF-8 LF no BOM on source/docs/YAML, CRLF no BOM on .cmd, zero ctypes.windll).
2. Python bytecode compilation (py_compile) into %TEMP% (zero __pycache__ written to repo).
3. 64-bit .NET Framework csc.exe /warnaserror+ build of all 3 C# UIA helper files into %TEMP%.
4. Full unittest discovery (python -B -X utf8), rejecting expected failures and skips.
   GEMINI_VERIFY_ALLOW_SKIPS=1 permits up to GEMINI_VERIFY_MAX_SKIPS (default 12)
   skips for 'No interactive input desktop' only.
"""
from __future__ import annotations

import ast
from contextlib import suppress
import json
import os
from pathlib import Path
import py_compile
import re
import subprocess
import sys
import tempfile
import time

REPO_ROOT = Path(__file__).resolve().parents[1]
LF_SUFFIXES = frozenset({'.py', '.cs', '.ps1', '.json', '.md', '.yml', '.yaml', '.txt', '.toml'})
LF_NAMES = frozenset({'.gitattributes', '.gitignore'})
CS_FILES = (
    REPO_ROOT / 'gemini_bus' / 'dock_uia_helper.cs',
    REPO_ROOT / 'gemini_bus' / 'dock_uia_selectors.cs',
    REPO_ROOT / 'gemini_bus' / 'dock_uia_win32.cs',
)
_WINDLL_RE = re.compile(r'\bctypes\.windll\b')
_LOCAL_USER_PATH_RE = re.compile(
    r'(?i)(?:[A-Z]:[/\\]+Users[/\\]+|(?<![A-Za-z0-9_])/(?:Users|home)/)'
    r'(?![<{$%])(?=[\w.-]*\w)'
    r'(?!(?:user|username|your[-_]?user|example|alice|bob)(?![\w-]|\.\w| +[\w.-]+(?: +[\w.-]+)*[/\\]))'
    r'[\w.-]+(?: +[\w.-]+)*'
)


def _iter_hygiene_files() -> list[Path]:
    files: list[Path] = []
    for entry in sorted(REPO_ROOT.iterdir(), key=lambda p: p.name.casefold()):
        if entry.is_file() and (
            entry.name in LF_NAMES or entry.suffix.lower() in LF_SUFFIXES or entry.suffix.lower() == '.cmd'
        ):
            files.append(entry)
    for subdir in ('gemini_bus', 'tests', 'scripts', 'doc', 'skills', '.github'):
        base = REPO_ROOT / subdir
        if not base.is_dir():
            continue
        for path in sorted(base.rglob('*')):
            if not path.is_file() or '__pycache__' in path.parts:
                continue
            if path.name in LF_NAMES or path.suffix.lower() in LF_SUFFIXES or path.suffix.lower() == '.cmd':
                files.append(path)
    return files


def _iter_python_files() -> list[Path]:
    files = sorted(path for path in REPO_ROOT.glob('*.py') if path.is_file())
    for subdir in ('gemini_bus', 'tests', 'scripts'):
        base = REPO_ROOT / subdir
        if not base.is_dir():
            continue
        for path in sorted(base.rglob('*.py')):
            if '__pycache__' not in path.parts:
                files.append(path)
    return files


def _has_ctypes_windll_ast(tree: ast.AST) -> list[int]:
    lines: set[int] = set()
    aliases = {name: f'builtins.{name}' for name in ('getattr', 'vars', '__import__')}

    def windll_module(name: str) -> bool:
        return name == 'ctypes.windll' or name.startswith('ctypes.windll.')

    # Collect imports first because ast.walk visits nodes in breadth-first order.
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if windll_module(alias.name):
                    lines.add(node.lineno)
                if alias.asname:
                    aliases[alias.asname] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            if windll_module(node.module):
                lines.add(node.lineno)
            for alias in node.names:
                if node.module == 'ctypes' and alias.name in ('windll', '*'):
                    lines.add(node.lineno)
                if node.module in ('builtins', 'operator', 'importlib'):
                    aliases[alias.asname or alias.name] = f'{node.module}.{alias.name}'

    def qualified(expr: ast.expr) -> str:
        if isinstance(expr, ast.Name):
            return aliases.get(expr.id, expr.id)
        if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
            return f'{qualified(expr.value)}.{expr.attr}'
        return ''

    def namespace(expr: ast.expr) -> bool:
        return (isinstance(expr, ast.Attribute) and expr.attr == '__dict__'
                or isinstance(expr, ast.Call) and qualified(expr.func) == 'builtins.vars')

    def windll_key(expr: ast.expr) -> bool:
        return isinstance(expr, ast.Constant) and expr.value == 'windll'

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if node.attr == 'windll' or qualified(node) == 'ctypes.__dict__':
                lines.add(node.lineno)
        elif isinstance(node, ast.Subscript) and namespace(node.value) and windll_key(node.slice):
            lines.add(node.lineno)
        elif isinstance(node, ast.Call):
            func = qualified(node.func)
            if func in ('builtins.__import__', 'importlib.import_module'):
                names = node.args[:1] + [kw.value for kw in node.keywords if kw.arg == 'name']
                if any(isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                       and windll_module(arg.value) for arg in names):
                    lines.add(node.lineno)
            elif func == 'builtins.getattr':
                names = node.args[1:2] + [kw.value for kw in node.keywords if kw.arg == 'name']
                if any(map(windll_key, names)):
                    lines.add(node.lineno)
            elif func == 'operator.attrgetter' and any(map(windll_key, node.args)):
                lines.add(node.lineno)
            elif (isinstance(node.func, ast.Attribute) and node.func.attr == 'get'
                  and namespace(node.func.value) and node.args and windll_key(node.args[0])):
                lines.add(node.lineno)
    return sorted(lines)


def step_hygiene() -> list[str]:
    errors: list[str] = []
    checked = 0
    for path in _iter_hygiene_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        raw = path.read_bytes()
        checked += 1
        if raw.startswith(b'\xef\xbb\xbf'):
            errors.append(f'{rel}: UTF-8 BOM is forbidden')
            raw = raw[3:]
        try:
            text = raw.decode('utf-8')
        except UnicodeDecodeError as exc:
            errors.append(f'{rel}: invalid UTF-8 ({exc})')
            continue
        if path.suffix.lower() == '.cmd':
            expected = ''.join(line + '\r\n' for line in text.splitlines())
            if not text.endswith('\r\n') or text != expected:
                errors.append(f'{rel}: .cmd files must use CRLF line endings')
        else:
            if b'\r' in raw:
                errors.append(f'{rel}: must use LF line endings (found CR/CRLF)')

        rel_parts = path.relative_to(REPO_ROOT).parts
        if _LOCAL_USER_PATH_RE.search(text):
            errors.append(f'{rel}: forbidden local user path literal')

        source = len(rel_parts) == 1 or rel_parts[0] == 'gemini_bus'
        if path.suffix.lower() == '.py' and (source or rel_parts[0] in ('tests', 'scripts')):
            if source and _WINDLL_RE.search(text):
                errors.append(f'{rel}: forbidden ctypes.windll reference')
            try:
                tree = ast.parse(text, filename=rel)
            except SyntaxError as exc:
                errors.append(f'{rel}: syntax error ({exc})')
                continue
            bad_lines = _has_ctypes_windll_ast(tree)
            if bad_lines:
                errors.append(f'{rel}: forbidden ctypes.windll usage at line(s) {bad_lines}')

    if not errors:
        print(f'[1/4] Hygiene OK ({checked} files checked)')
    return errors


def step_py_compile() -> list[str]:
    errors: list[str] = []
    py_files = _iter_python_files()
    with tempfile.TemporaryDirectory(prefix='gemini_verify_pyc_') as tmp_dir:
        tmp_root = Path(tmp_dir)
        for idx, path in enumerate(py_files):
            rel = path.relative_to(REPO_ROOT).as_posix()
            cfile = tmp_root / f'{idx:03d}_{path.stem}.pyc'
            try:
                py_compile.compile(str(path), cfile=str(cfile), doraise=True)
            except py_compile.PyCompileError as exc:
                errors.append(f'{rel}: {exc}')
    if not errors:
        print(f'[2/4] py_compile OK ({len(py_files)} files, compiled into temp dir)')
    return errors


def _find_csc_64() -> tuple[Path, Path]:
    # Share GetWindowsDirectoryW, Framework64 and the full reparse checks with the runtime.
    from gemini_bus.dock_uia_win32 import _find_csc

    csc, wpf = _find_csc()
    if csc is None or wpf is None:
        raise FileNotFoundError('Missing or unsafe 64-bit .NET Framework 4.x compiler/WPF assemblies')
    return csc, wpf


def step_csc_compile() -> list[str]:
    missing_src = [str(p.relative_to(REPO_ROOT).as_posix()) for p in CS_FILES if not p.is_file()]
    if missing_src:
        return [f'Missing C# helper source file(s): {", ".join(missing_src)}']
    try:
        csc, wpf = _find_csc_64()
    except FileNotFoundError as exc:
        return [str(exc)]

    with tempfile.TemporaryDirectory(prefix='gemini_verify_csc_') as tmp_dir:
        exe_out = Path(tmp_dir) / 'dock_uia_helper_verify.exe'
        cmd = [
            str(csc),
            '/noconfig',
            '/nologo',
            '/utf8output',
            '/codepage:65001',
            '/optimize+',
            '/platform:x64',
            '/warnaserror+',
            f'/out:{exe_out}',
            f'/r:{wpf / "UIAutomationClient.dll"}',
            f'/r:{wpf / "UIAutomationTypes.dll"}',
            f'/r:{wpf / "WindowsBase.dll"}',
            '/r:System.dll',
            '/r:System.Core.dll',
            '/r:System.Management.dll',
            '/r:System.Web.Extensions.dll',
            *(str(p) for p in CS_FILES),
        ]
        res = subprocess.run(
            cmd,
            cwd=REPO_ROOT,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=60,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        if res.returncode != 0 or not exe_out.is_file() or exe_out.stat().st_size == 0:
            detail = ((res.stdout or '') + '\n' + (res.stderr or '')).strip()
            return [f'csc.exe /warnaserror+ failed (rc={res.returncode}): {detail}']
        size = exe_out.stat().st_size
    print(f'[3/4] csc.exe (64-bit /warnaserror+) OK ({len(CS_FILES)} files -> {size} bytes, temp exe cleaned)')
    return []


_ALLOWED_HEADLESS_SKIP_REASON = 'No interactive input desktop'
_DEFAULT_MAX_HEADLESS_SKIPS = 12
_UNITTEST_TIMEOUT = 600
_UNITTEST_RUNNER = """
import json
from pathlib import Path
import sys
import unittest

suite = unittest.defaultTestLoader.discover('tests')
result = unittest.TextTestRunner(verbosity=2).run(suite)
Path(sys.argv[1]).write_text(json.dumps({
    'ran': result.testsRun,
    'skipped': len(result.skipped),
    'expected_failures': len(result.expectedFailures),
    'skip_reasons': [reason for _, reason in result.skipped],
    'was_successful': result.wasSuccessful(),
}), encoding='utf-8')
sys.exit(not result.wasSuccessful())
"""


def step_unittest() -> int:
    from gemini_bus.executor import create_kill_job, terminate_tree

    print('[4/4] Running full unittest suite (python -B -X utf8)...', flush=True)
    with tempfile.TemporaryDirectory(prefix='gemini_verify_tests_') as tmp_dir:
        summary = Path(tmp_dir) / 'result.json'
        proc = subprocess.Popen(
            [sys.executable, '-B', '-X', 'utf8', '-c', _UNITTEST_RUNNER, str(summary)],
            cwd=REPO_ROOT, stderr=subprocess.STDOUT,
        )
        # Restricted Windows sessions can deny taskkill /T even for our own descendants.
        job = None
        try:
            if os.name == 'nt' and getattr(proc, '_handle', None):
                with suppress(OSError):
                    job = create_kill_job()
                    if job is not None:
                        job.assign(int(proc._handle))
            rc = proc.wait(timeout=_UNITTEST_TIMEOUT)
        except subprocess.TimeoutExpired:
            if os.name == 'nt':
                from gemini_bus.config import _windows_dir

                taskkill = _windows_dir() / 'System32' / 'taskkill.exe'
                with suppress(OSError, subprocess.TimeoutExpired):
                    subprocess.run([str(taskkill), '/F', '/T', '/PID', str(proc.pid)], timeout=10)
            terminate_tree(job, proc)
            with suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=10)
            print(f'FAIL [unittest]: timed out after {_UNITTEST_TIMEOUT}s', file=sys.stderr)
            return 1
        finally:
            if job is not None:
                job.close()
        try:
            result = json.loads(summary.read_text(encoding='utf-8'))
            ran, skipped = result['ran'], result['skipped']
            expected_failures = result.get('expected_failures', 0)
            skip_reasons = result['skip_reasons']
            successful = result['was_successful']
            if type(expected_failures) is not int or expected_failures < 0:
                raise ValueError('invalid expected_failures count')
            if (type(ran) is not int or type(skipped) is not int or skipped < 0
                    or not isinstance(skip_reasons, list) or len(skip_reasons) != skipped):
                raise ValueError('inconsistent test or skip counts')
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f'FAIL [unittest]: missing or invalid result summary ({exc})', file=sys.stderr)
            return rc or 1

    print(f'[4/4] unittest summary: ran={ran}, skipped={skipped}, expected_failures={expected_failures}', flush=True)
    if report := os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(report, 'a', encoding='utf-8', newline='\n') as stream:
            print(f'- Tests run: **{ran}**. Skips: **{skipped}**, including '
                  f'**{skip_reasons.count(_ALLOWED_HEADLESS_SKIP_REASON)}** GUI/HWND skips.', file=stream)
            if expected_failures:
                print(f'- Forbidden expected failures: **{expected_failures}**.', file=stream)
    if expected_failures:
        print(f'FAIL [unittest]: {expected_failures} expectedFailure test(s) are forbidden; '
              'fix the tests and remove @expectedFailure', file=sys.stderr)
        return 1
    if rc != 0 or successful is not True:
        return rc or 1
    if ran <= 0:
        print('FAIL [unittest]: 0 tests ran (test discovery failure)', file=sys.stderr)
        return 1
    if os.environ.get('GEMINI_VERIFY_ALLOW_SKIPS') == '1':
        raw_cap = os.environ.get('GEMINI_VERIFY_MAX_SKIPS')
        try:
            max_skips = int(raw_cap or _DEFAULT_MAX_HEADLESS_SKIPS)
            if max_skips < 0:
                raise ValueError
        except ValueError:
            print(f'FAIL [unittest]: invalid GEMINI_VERIFY_MAX_SKIPS={raw_cap!r} '
                  '(expected a non-negative integer)', file=sys.stderr)
            return 1
        if skipped > max_skips:
            print(f'FAIL [unittest]: {skipped} skipped test(s) exceed allowed cap ({max_skips})', file=sys.stderr)
            return 1
        unexpected = [r for r in skip_reasons if r != _ALLOWED_HEADLESS_SKIP_REASON]
        if unexpected:
            print(
                f'FAIL [unittest]: disallowed skip reason(s) under GEMINI_VERIFY_ALLOW_SKIPS=1 '
                f'(allowed only {_ALLOWED_HEADLESS_SKIP_REASON!r}, '
                f'unexpected={unexpected!r})',
                file=sys.stderr,
            )
            return 1
    elif skipped > 0:
        print(
            f'FAIL [unittest]: {skipped} unexpected skipped test(s) '
            '(set GEMINI_VERIFY_ALLOW_SKIPS=1 only for headless Session 0 runs)',
            file=sys.stderr,
        )
        return 1
    return 0


def main() -> int:
    t0 = time.perf_counter()
    for name, fn in (
        ('Hygiene', step_hygiene),
        ('py_compile', step_py_compile),
        ('csc.exe', step_csc_compile),
    ):
        errors = fn()
        if errors:
            print(f'FAIL [{name}]:', file=sys.stderr)
            for err in errors:
                print(f'  - {err}', file=sys.stderr)
            return 1

    rc = step_unittest()
    elapsed = time.perf_counter() - t0
    if rc != 0:
        print(f'FAIL [unittest]: exited with code {rc} ({elapsed:.2f}s)', file=sys.stderr)
        return rc
    print(f'ALL VERIFICATION GATES PASSED in {elapsed:.2f}s')
    return 0


if __name__ == '__main__':
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(REPO_ROOT))
    raise SystemExit(main())
