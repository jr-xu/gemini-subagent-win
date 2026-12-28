"""One-command local and CI verification gate for gemini-subagent-win.

Runs 4 checks in order and exits 0 only if all pass:
1. Repository hygiene (UTF-8 LF no BOM on source/docs/YAML, CRLF no BOM on .cmd, zero ctypes.windll).
2. Python bytecode compilation (py_compile) into %TEMP% (zero __pycache__ written to repo).
3. 64-bit .NET Framework csc.exe /warnaserror+ build of all 3 C# UIA helper files into %TEMP%.
4. Full unittest suite (python -B -X utf8 -m unittest discover -s tests -v), failing on unexpected skips
   unless GEMINI_VERIFY_ALLOW_SKIPS=1 (which permits ONLY 'No interactive input desktop' skips).
"""
from __future__ import annotations

import ast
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


def _iter_hygiene_files() -> list[Path]:
    files: list[Path] = []
    for entry in sorted(REPO_ROOT.iterdir(), key=lambda p: p.name.casefold()):
        if entry.is_file() and (
            entry.name in LF_NAMES or entry.suffix.lower() in LF_SUFFIXES or entry.suffix.lower() == '.cmd'
        ):
            files.append(entry)
    instructions = REPO_ROOT / 'bus' / 'INSTRUCTIONS.md'
    if instructions.is_file():
        files.append(instructions)
    for subdir in ('gemini_bus', 'tests', 'scripts', 'doc', '.github'):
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
    files: list[Path] = []
    for subdir in ('gemini_bus', 'tests', 'scripts'):
        base = REPO_ROOT / subdir
        if not base.is_dir():
            continue
        for path in sorted(base.rglob('*.py')):
            if '__pycache__' not in path.parts:
                files.append(path)
    return files


def _has_ctypes_windll_ast(tree: ast.AST) -> list[int]:
    ctypes_names = {'ctypes'}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == 'ctypes':
                    ctypes_names.add(alias.asname or 'ctypes')
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == 'windll':
            if isinstance(node.value, ast.Name) and node.value.id in ctypes_names:
                lines.append(node.lineno)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == 'ctypes.windll':
                    lines.append(node.lineno)
        elif isinstance(node, ast.ImportFrom) and node.module == 'ctypes':
            for alias in node.names:
                if alias.name == 'windll':
                    lines.append(node.lineno)
    return sorted(set(lines))


def step_hygiene() -> list[str]:
    errors: list[str] = []
    checked = 0
    for path in _iter_hygiene_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        raw = path.read_bytes()
        checked += 1
        if raw.startswith(b'\xef\xbb\xbf'):
            errors.append(f'{rel}: UTF-8 BOM is forbidden')
            continue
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

        if path.suffix.lower() == '.py' and path.relative_to(REPO_ROOT).parts[0] in ('gemini_bus', 'tests', 'scripts'):
            if path.relative_to(REPO_ROOT).parts[0] == 'gemini_bus' and _WINDLL_RE.search(text):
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
    sysroot = Path(os.environ.get('SystemRoot') or r'C:\Windows')
    base = sysroot / 'Microsoft.NET' / 'Framework64' / 'v4.0.30319'
    csc = base / 'csc.exe'
    wpf = base / 'WPF'
    required = (
        csc,
        wpf / 'UIAutomationClient.dll',
        wpf / 'UIAutomationTypes.dll',
        wpf / 'WindowsBase.dll',
    )
    missing = [str(p) for p in required if not p.is_file()]
    if missing:
        raise FileNotFoundError('Missing 64-bit .NET Framework 4.x compiler/WPF assemblies: ' + ', '.join(missing))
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
_RAN_RE = re.compile(r'^Ran (\d+) tests? in ')
_SKIPPED_SUMMARY_RE = re.compile(r'\bskipped=(\d+)\b')
_SKIPPED_LINE_RE = re.compile(
    r'^test_[A-Za-z0-9_]+\s+\([^)]+\)(?:\s+\[[^\]]+\])?\s+\.\.\.\s+skipped\s+(?P<reason>.+)$'
)
_TEST_HEADER_RE = re.compile(r'^test_[A-Za-z0-9_]+\s+\([^)]+\)(?:\s+\[[^\]]+\])?$')
_DOCSTRING_SKIP_RE = re.compile(r'^.+\s+\.\.\.\s+skipped\s+(?P<reason>.+)$')


def _parse_skip_reason(raw_reason: str) -> str:
    text = (raw_reason or '').strip()
    if not text:
        return ''
    try:
        parsed = ast.literal_eval(text)
        if isinstance(parsed, str):
            return parsed
    except (SyntaxError, ValueError):
        pass
    return text.strip('\'"')


def _parse_unittest_counts(lines: list[str]) -> tuple[int, int, list[str]]:
    ran = 0
    skipped_summary: int | None = None
    skip_reasons: list[str] = []
    prev_test_header = False
    for line in lines:
        s = line.strip()
        m_skip_line = _SKIPPED_LINE_RE.search(s)
        if m_skip_line:
            skip_reasons.append(_parse_skip_reason(m_skip_line.group('reason') or ''))
            prev_test_header = False
        elif prev_test_header and (m_doc_skip := _DOCSTRING_SKIP_RE.match(s)):
            skip_reasons.append(_parse_skip_reason(m_doc_skip.group('reason') or ''))
            prev_test_header = False
        else:
            prev_test_header = bool(_TEST_HEADER_RE.match(s))
        m_ran = _RAN_RE.match(s)
        if m_ran:
            ran = int(m_ran.group(1))
        if s.startswith(('OK', 'FAILED')):
            m_skip = _SKIPPED_SUMMARY_RE.search(s)
            if m_skip:
                skipped_summary = int(m_skip.group(1))
    skipped = skipped_summary if skipped_summary is not None else len(skip_reasons)
    return ran, skipped, skip_reasons


def step_unittest() -> int:
    print('[4/4] Running full unittest suite (python -B -X utf8 -m unittest discover -s tests -v)...', flush=True)
    proc = subprocess.Popen(
        [sys.executable, '-B', '-X', 'utf8', '-m', 'unittest', 'discover', '-s', 'tests', '-v'],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding='utf-8',
        errors='replace',
    )
    lines: list[str] = []
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            lines.append(line)
            sys.stdout.write(line)
            sys.stdout.flush()
    finally:
        proc.stdout.close()
    rc = proc.wait()
    ran, skipped, skip_reasons = _parse_unittest_counts(lines)
    print(f'[4/4] unittest summary: ran={ran}, skipped={skipped}', flush=True)
    if rc != 0:
        return rc
    if ran <= 0:
        print('FAIL [unittest]: 0 tests ran (test discovery failure)', file=sys.stderr)
        return 1
    if skipped > 0:
        if os.environ.get('GEMINI_VERIFY_ALLOW_SKIPS') != '1':
            print(
                f'FAIL [unittest]: {skipped} unexpected skipped test(s) '
                '(set GEMINI_VERIFY_ALLOW_SKIPS=1 only for headless Session 0 runs)',
                file=sys.stderr,
            )
            return 1
        unexpected = [r for r in skip_reasons if r != _ALLOWED_HEADLESS_SKIP_REASON]
        if unexpected or len(skip_reasons) != skipped:
            print(
                f'FAIL [unittest]: disallowed skip reason(s) under GEMINI_VERIFY_ALLOW_SKIPS=1 '
                f'(allowed only {_ALLOWED_HEADLESS_SKIP_REASON!r}; parsed={len(skip_reasons)}/{skipped}, '
                f'unexpected={unexpected!r})',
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
    raise SystemExit(main())
