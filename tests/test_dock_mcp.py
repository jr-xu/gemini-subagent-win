"""Repository hygiene, zero-dependency, encoding, and cross-module static contract tests."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gemini_bus.dock_uia as uia_mod
import gemini_bus.shims as shims_mod

from tests._helpers import REPO_ROOT, IsolatedBusTestCase


class TestRepoHygiene(IsolatedBusTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(os, 'fsync', lambda _fd: None))
    def test_hygiene_ascii_crlf_zero_third_party_zero_clipboard_zero_codex(self):
        attrs_file = REPO_ROOT / '.gitattributes'
        self.assertTrue(attrs_file.is_file())
        attrs = attrs_file.read_text(encoding='utf-8').splitlines()
        self.assertIn('* text=auto eol=lf', attrs)
        self.assertIn('*.cmd text eol=crlf', attrs)
        for ext in ('py', 'ps1', 'cs', 'md', 'txt', 'json'):
            self.assertIn(f'*.{ext} text eol=lf', attrs)
        self.assertNotIn('.agy-bus/', '\n'.join(attrs))
        ignored = (REPO_ROOT / '.gitignore').read_text(encoding='utf-8').splitlines()
        self.assertIn('bus/.tmp-*', ignored)
        self.assertIn('bus/INSTRUCTIONS.md', ignored)
        self.assertIn('.gemini-bus/', ignored)
        self.assertNotIn('.agy-bus/', ignored)
        wrapper = (REPO_ROOT / 'gemini-subagent-mcp.cmd').read_bytes().decode('ascii')
        self.assertEqual(wrapper.splitlines(), [
            '@echo off',
            'setlocal DisableDelayedExpansion',
            'set "GEMINI_BUS_MCP=1"',
            '"%~dp0gemini-bus.cmd" mcp',
        ])

        for name in ('gemini-subagent-mcp.cmd', 'gemini-bus.cmd', '一键启用.cmd', '一键停用.cmd'):
            raw = (REPO_ROOT / name).read_bytes()
            if name.startswith('一键'):
                self.assertFalse(raw.startswith(b'\xef\xbb\xbf'), name)
                text = raw.decode('utf-8')
                self.assertIn('"%SystemRoot%\\System32\\chcp.com" 65001 >nul 2>nul', text.splitlines(), name)
            else:
                text = raw.decode('ascii')
            self.assertTrue(text.endswith('\r\n'), name)
            self.assertEqual(text, ''.join(line + '\r\n' for line in text.splitlines()), name)

        # 2. Zero third-party Python dependencies across all gemini_bus/*.py
        stdlib = sys.stdlib_module_names
        for py_file in (REPO_ROOT / 'gemini_bus').glob('*.py'):
            src = py_file.read_text(encoding='utf-8')
            self.assertNotRegex(src, r'\bctypes\.windll\b', py_file.name)
            tree = ast.parse(src, filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split('.')[0]
                        self.assertTrue(
                            top in stdlib or top == 'gemini_bus',
                            f'Third-party import {top!r} in {py_file.name}',
                        )
                elif isinstance(node, ast.ImportFrom):
                    if node.level == 0 and node.module:
                        top = node.module.split('.')[0]
                        self.assertTrue(
                            top in stdlib or top == 'gemini_bus',
                            f'Third-party import {top!r} in {py_file.name}',
                        )

            # 3. Zero Codex references anywhere in gemini_bus/*.py
            low = src.lower()
            for forbidden in ('codex', 'app-server', 'sandboxpolicy'):
                self.assertNotIn(forbidden, low, f'Forbidden Codex reference {forbidden!r} in {py_file.name}')

        # 4. Zero clipboard hijacking APIs in dock / mcp modules (including all split C# helper files)
        cs_files = ('dock_uia_helper.cs', 'dock_uia_selectors.cs', 'dock_uia_win32.cs')
        self.assertEqual(uia_mod.HELPER_CS, REPO_ROOT / 'gemini_bus/dock_uia_helper.cs')
        self.assertEqual(tuple(uia_mod.HELPER_CS_FILES), tuple(REPO_ROOT / 'gemini_bus' / n for n in cs_files))
        clipboard_tokens = ('clipboard', 'pyperclip', 'clip.exe', '.setfocus(')
        for mod_name in ('dock.py', 'dock_uia.py', 'dock_uia_win32.py', 'mcp_server.py', *cs_files):
            p = REPO_ROOT / 'gemini_bus' / mod_name
            self.assertTrue(p.is_file(), f'Missing expected module {mod_name}')
            raw_bytes = p.read_bytes()
            self.assertFalse(raw_bytes.startswith(b'\xef\xbb\xbf'), f'UTF-8 BOM found in {mod_name}')
            self.assertNotIn(b'\r\n', raw_bytes, f'CRLF found in {mod_name}')
            text = raw_bytes.decode('utf-8')
            low = text.lower()
            for tok in clipboard_tokens:
                self.assertNotIn(tok, low, f'Clipboard API {tok!r} found in {mod_name}')
            for forbidden in ('codex', 'app-server', 'sandboxpolicy'):
                self.assertNotIn(forbidden, low, f'Forbidden Codex reference {forbidden!r} in {mod_name}')
            self.assertNotIn('.SetFocus(', text, mod_name)

        helper = (REPO_ROOT / 'gemini_bus/dock_uia_helper.cs').read_text(encoding='utf-8')
        self.assertEqual(uia_mod._HELPER_CS, helper)

        paths = list((REPO_ROOT / 'gemini_bus').glob('*.py'))
        paths.extend((REPO_ROOT / 'gemini_bus').glob('*.cs'))
        paths.extend(REPO_ROOT / name for name in (
            'gemini-bus.cmd', 'gemini-subagent-mcp.cmd',
            '一键启用.cmd', '一键停用.cmd', 'README.md', 'Gemini提示词.txt', '.gitignore',
        ))
        for path in paths:
            key = path.relative_to(REPO_ROOT).as_posix()
            matches = [line for line in path.read_text(encoding='utf-8').splitlines() if 'agy' in line.casefold()]
            self.assertEqual(matches, [], key)

        shims_mod.sync_channel(self.bus)
        self.assertEqual({p.name for p in self.bus.iterdir()}, {'in', 'out', 'logs', 'INSTRUCTIONS.md'})
        self.assertFalse(list(self.bus.rglob('*.ps1')))
        for local in (False, True):
            instructions = shims_mod.render_instructions(local)
            self.assertNotIn('agy', instructions.casefold())
            self.assertNotIn('.ps1', instructions.casefold())
        raw = (self.bus / 'INSTRUCTIONS.md').read_bytes()
        self.assertFalse(raw.startswith(b'\xef\xbb\xbf'))
        self.assertEqual(raw.decode('utf-8'), shims_mod.render_instructions(False))

    def test_skill_contracts(self):
        import gemini_bus.mcp_server as mcp_mod

        skill_path = REPO_ROOT / 'skills' / 'gemini-subagent' / 'SKILL.md'
        self.assertTrue(skill_path.is_file(), 'Missing skills/gemini-subagent/SKILL.md')
        raw = skill_path.read_bytes()
        self.assertFalse(raw.startswith(b'\xef\xbb\xbf'))
        self.assertNotIn(b'\r\n', raw)
        text = raw.decode('utf-8')
        lines = text.splitlines()
        self.assertLessEqual(len(lines), 90, f'SKILL.md exceeded 90-line budget: {len(lines)} lines')

        # All MCP tool names registered in TOOL_DEFINITIONS must be documented in SKILL.md.
        for tool in mcp_mod.TOOL_DEFINITIONS:
            self.assertIn(tool['name'], text, f"Missing MCP tool {tool['name']} in SKILL.md")

        # Core gemini_dock_info health fields, zero-token CLI wait, handoff contract, and CLI fallback flags.
        for token in (
            'default_model', 'bus_worker_alive', 'mounted_folders', 'has_doc', 'has_input',
            'iconic', 'busy', 'active_task_ids',
            'dock wait', '--any', 'result_path', 'result.md', 'DONE', 'wait_seconds', '165s',
            'host_commands', 'request_id', 'cancel_all', '--detach', '--omit-reply', '--prompt-file',
        ):
            self.assertIn(token, text, f'Missing contract token {token!r} in SKILL.md')

        # Key Windows primary-desktop error codes must remain in the recovery reference.
        for code in (
            'needs_login', 'needs_approval', 'window_blocked_by_approval', 'user_draft_present',
            'dock_busy', 'startup_timeout', 'timed_out', 'interrupted', 'missing_done_marker',
            'ambiguous', 'recursion_blocked', 'cancel_unconfirmed', 'session_busy',
            'request_id_conflict', 'worker_not_running', 'config_error', 'result_too_large',
        ):
            self.assertIn(code, text, f'Missing error code {code!r} in SKILL.md')

        # Guard against regression back to hardcoded models or removed UIA chat fallback.
        for forbidden in ('model: "neon"', '"helium"', '"carbon"', 'reply_source: "uia"', 'result_file_missing'):
            self.assertNotIn(forbidden, text, f'Forbidden stale token {forbidden!r} in SKILL.md')


if __name__ == '__main__':
    unittest.main()
