"""ANSI cleaning, smart failure evidence windows, and byte-cursor / line-range log readers."""
from __future__ import annotations

from collections import deque
import codecs
from contextlib import ExitStack
import os
from pathlib import Path
import re
import stat

from .config import assert_real_dir_ancestors, is_name_surrogate_reparse, pin_dir_handles

ANSI_RE = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\^_]')
CURSOR_RE = re.compile(r'^b:(\d+):(\d+)$')
ERROR_ANCHOR_RE = re.compile(
    r'(Traceback \(most recent call last\)|AssertionError|SyntaxError|ImportError|'
    r'ModuleNotFoundError|FileNotFoundError|PermissionError|TypeError|ValueError|'
    r'RuntimeError|KeyError|AttributeError|NameError|Exception:|Error:|ERROR[: ]|'
    r'FAILED\b|FAIL:|npm ERR!|fatal:|CommandNotFoundException|ParseException|'
    r'Cannot find path|The term .+ is not recognized)',
    re.I,
)

MAX_SUMMARY_CHARS = 3600
MAX_SUMMARY_LINES = 45
MAX_SUMMARY_BYTES = 50 * 1024 * 1024  # Upper limit for max_log_bytes.
_STREAM_CHUNK_BYTES = 64 * 1024


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub('', text).replace('\0', '')


def parse_cursor(cursor: str) -> tuple[int, int] | None:
    m = CURSOR_RE.fullmatch(cursor.strip())
    if not m:
        return None
    byte_off = int(m.group(1))
    line_num = int(m.group(2))
    if byte_off < 0 or line_num < 1:
        return None
    return byte_off, line_num


def make_cursor(byte_offset: int, line_num: int) -> str:
    return f'b:{max(0, int(byte_offset))}:{max(1, int(line_num))}'


def _open_regular_log(path: Path):
    assert_real_dir_ancestors(path.parent)
    with ExitStack() as pins:
        if not pin_dir_handles((path.parent,), pins):
            raise ValueError(f'日志目录不能是符号链接、联接点或非目录: {path.parent}')
        before = path.lstat()
        if is_name_surrogate_reparse(before) or not stat.S_ISREG(before.st_mode):
            raise ValueError('日志路径必须指向普通文件。')
        stream = path.open('rb')
        try:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
                raise ValueError('打开日志期间文件发生变化。')
            return stream
        except BaseException:
            stream.close()
            raise


def _read_capped_chunks(f, byte_limit: int, state: dict, chunk_size: int = _STREAM_CHUNK_BYTES):
    """Yield UTF-8-boundary-aligned raw byte chunks within byte_limit; updates state."""
    bytes_read = 0
    bytes_capped = False
    carry = b''
    while bytes_read < byte_limit:
        raw = f.read(min(chunk_size, byte_limit - bytes_read))
        if not raw:
            break
        bytes_read += len(raw)
        data = carry + raw
        tail_len = _incomplete_utf8_tail_len(data)
        if tail_len:
            carry = data[-tail_len:]
            data = data[:-tail_len]
        else:
            carry = b''
        if data:
            yield data
    if bytes_read >= byte_limit and f.read(1):
        bytes_capped = True
    if carry and not bytes_capped:
        yield carry
    state['bytes_read'] = bytes_read - (len(carry) if bytes_capped else 0)
    state['bytes_capped'] = bytes_capped


def _stream_capped_lines(f, byte_limit: int, state: dict, on_piece, on_end) -> None:
    """Stream raw byte pieces per line within byte_limit, preserving offsets & trailing-CR strip."""
    line_open = False
    line_start = 0
    line_raw_len = 0
    cr_run = 0
    file_pos = 0
    last_ended_nl = False

    def feed_seg(seg: bytes) -> None:
        nonlocal cr_run, line_raw_len
        line_raw_len += len(seg)
        stripped = seg.rstrip(b'\r')
        trailing_cr = len(seg) - len(stripped)
        if stripped:
            while cr_run > 0:
                step = min(cr_run, _STREAM_CHUNK_BYTES)
                on_piece(b'\r' * step)
                cr_run -= step
            on_piece(stripped)
            cr_run = trailing_cr
        else:
            cr_run += trailing_cr

    for chunk in _read_capped_chunks(f, byte_limit, state):
        parts = chunk.split(b'\n')
        last_i = len(parts) - 1
        for i, part in enumerate(parts):
            if i < last_i:
                if not line_open:
                    line_start = file_pos
                    line_raw_len = 0
                    cr_run = 0
                if part:
                    feed_seg(part)
                on_end(line_start, line_raw_len, True)
                file_pos += len(part) + 1
                line_open = False
                last_ended_nl = True
            elif part:
                if not line_open:
                    line_start = file_pos
                    line_raw_len = 0
                    cr_run = 0
                    line_open = True
                feed_seg(part)
                file_pos += len(part)
                last_ended_nl = False
    if line_open:
        on_end(line_start, line_raw_len, False)
    state['has_trailing_nl'] = last_ended_nl


def _error_anchor_feed(match_state: list, seg: str, *, final: bool = False) -> None:
    """Track ERROR_ANCHOR_RE across streamed pieces of one line without holding full lines."""
    if match_state[0]:
        return
    window = (match_state[1] + seg) if match_state[1] else seg
    if not window:
        return
    probe = window if final else (window + 'a')
    if ERROR_ANCHOR_RE.search(probe):
        match_state[0] = True
        match_state[1] = ''
        return
    low = window.lower()
    if match_state[2] and ' is not recognized' in low:
        match_state[0] = True
        match_state[1] = ''
        return
    if not match_state[2]:
        pos = low.find('the term ')
        if pos >= 0 and pos + 9 < len(low):
            match_state[2] = True
    match_state[1] = '' if final else window[-64:]


def _joined_prefix(views: list[tuple[str, str, int]], limit: int) -> str:
    if limit <= 0:
        return ''
    out: list[str] = []
    remaining = limit
    for idx, (head, _tail, _length) in enumerate(views):
        if idx > 0:
            if remaining <= 0:
                break
            out.append('\n')
            remaining -= 1
        if remaining <= 0:
            break
        if len(head) >= remaining:
            out.append(head[:remaining])
            break
        out.append(head)
        remaining -= len(head)
    return ''.join(out)


def _joined_suffix(views: list[tuple[str, str, int]], limit: int) -> str:
    if limit <= 0:
        return ''
    out: list[str] = []
    remaining = limit
    for idx, (_head, tail, _length) in enumerate(reversed(views)):
        if idx > 0:
            if remaining <= 0:
                break
            out.append('\n')
            remaining -= 1
        if remaining <= 0:
            break
        if len(tail) >= remaining:
            out.append(tail[-remaining:])
            break
        out.append(tail)
        remaining -= len(tail)
    out.reverse()
    return ''.join(out)


def summarize_log(
    log_path: Path,
    exit_code: int | None,
    status: str,
    log_bytes: int,
    log_capped: bool,
) -> tuple[str, dict | None, bool, int]:
    """Build gemini-bus style bounded summary + exact next_read range in O(1) memory."""
    is_error_mode = exit_code not in (None, 0) or status in ('failed', 'timed_out')
    head_n, tail_n = 10, 25
    byte_limit = MAX_SUMMARY_BYTES
    stream_state = {'bytes_read': 0, 'bytes_capped': False, 'has_trailing_nl': False}

    readable = 0
    total_chars = 0
    head_views: list[tuple[str, str, int]] = []
    tail_views: deque[tuple[str, str, int]] = deque(maxlen=tail_n)
    recent_err: deque[tuple[int, tuple[str, str, int]]] = deque(maxlen=32)
    anchor: int | None = None
    anchor_start = 0
    anchor_end_target = 0
    anchor_window: list[tuple[str, str, int]] = []

    head_parts: list[str] = []
    head_len = 0
    tail_buf = ''
    line_len = 0
    err_state = [False, '', False]

    def on_piece(raw_seg: bytes) -> None:
        nonlocal head_len, tail_buf, line_len
        seg = raw_seg.decode('utf-8', errors='replace')
        if not seg:
            return
        line_len += len(seg)
        if head_len < MAX_SUMMARY_CHARS:
            take = seg[:MAX_SUMMARY_CHARS - head_len]
            head_parts.append(take)
            head_len += len(take)
        if len(seg) >= MAX_SUMMARY_CHARS:
            tail_buf = seg[-MAX_SUMMARY_CHARS:]
        else:
            combined = tail_buf + seg
            tail_buf = combined[-MAX_SUMMARY_CHARS:] if len(combined) > MAX_SUMMARY_CHARS else combined
        if is_error_mode:
            _error_anchor_feed(err_state, seg, final=False)

    def on_end(_line_start: int, _raw_len: int, _ended_nl: bool) -> None:
        nonlocal readable, total_chars, anchor, anchor_start, anchor_end_target, anchor_window
        nonlocal head_len, tail_buf, line_len
        idx = readable
        readable += 1
        total_chars += line_len
        if is_error_mode and err_state[1]:
            _error_anchor_feed(err_state, '', final=True)
        head_str = ''.join(head_parts)
        view = (head_str, tail_buf, line_len)

        if idx < MAX_SUMMARY_LINES:
            head_views.append(view)
        elif idx == MAX_SUMMARY_LINES:
            if is_error_mode:
                head_views.clear()
            else:
                del head_views[head_n:]

        if is_error_mode:
            recent_err.append((idx, view))
            if err_state[0]:
                anchor = idx
                anchor_start = max(0, idx - 8)
                anchor_end_target = idx + 22
                anchor_window = [v for i, v in recent_err if i >= anchor_start]
            elif anchor is not None and idx < anchor_end_target:
                anchor_window.append(view)
        else:
            tail_views.append(view)

        head_parts.clear()
        head_len = 0
        tail_buf = ''
        line_len = 0
        err_state[0] = False
        err_state[1] = ''
        err_state[2] = False

    try:
        with _open_regular_log(log_path) as f:
            _stream_capped_lines(f, byte_limit, stream_state, on_piece, on_end)
    except (OSError, ValueError):
        return '', None, False, 0

    if stream_state['bytes_capped']:
        log_capped = True
        log_bytes = byte_limit
    if readable == 0:
        return '', None, False, 0

    header_parts: list[str] = []
    if log_capped:
        header_parts.append(f'[日志已截断至 {log_bytes} 字节，可读取 {readable} 行]')
    if status == 'timed_out':
        header_parts.append('命令执行超时，已终止进程树。')
    elif status == 'cancelled':
        header_parts.append('已按请求取消命令。')
    elif exit_code not in (None, 0):
        header_parts.append(f'命令退出码为 {exit_code}。')
    header = ('\n'.join(header_parts) + '\n') if header_parts else ''

    if readable <= MAX_SUMMARY_LINES and not log_capped:
        total_len = total_chars + max(0, readable - 1)
        if len(header) + total_len <= MAX_SUMMARY_CHARS:
            return header + '\n'.join(v[0] for v in head_views), None, False, readable

    rel_log = f'logs/{log_path.name}'
    hint = f'请查看 {rel_log} 或运行 gemini-bus.cmd logs'
    if is_error_mode:
        if anchor is not None:
            start = anchor_start
            window = anchor_window
        else:
            start = max(0, readable - 32)
            window = [v for _, v in recent_err]
        end = start + len(window)
        # Reserve the widest possible range label, then expand by whole lines.
        pivot = anchor if anchor is not None else end - 1
        kept_start, kept_end = pivot, pivot + 1

        def range_header(first: int, last: int) -> str:
            return f'{header}[第 {first}–{last} 行，共 {readable} 行]\n'

        notice = f'\n...[内容已截断，{hint}]'
        budget = MAX_SUMMARY_CHARS - len(range_header(pivot + 1, end))
        if len(notice) >= budget:
            notice = ''
        budget -= len(notice)
        pivot_head, pivot_tail, pivot_len = window[pivot - start]
        clipped = pivot_len > budget
        if clipped:
            if budget <= 0:
                body = ''
            else:
                body = pivot_head[:budget] if anchor is not None else pivot_tail[-budget:]
        else:
            remaining = budget - pivot_len
            before = remaining // 3
            while kept_start > start or kept_end < end:
                left = window[kept_start - 1 - start][2] + 1 if kept_start > start else remaining + 1
                right = window[kept_end - start][2] + 1 if kept_end < end else remaining + 1
                if left <= remaining and (left <= before or right > remaining):
                    kept_start -= 1
                    remaining -= left
                    before -= left
                elif right <= remaining:
                    kept_end += 1
                    remaining -= right
                else:
                    break
            body = '\n'.join(window[i - start][0] for i in range(kept_start, kept_end))
        prefix = range_header(kept_start + 1, kept_end)
        summary = prefix + body + notice
        if kept_start == 0 and kept_end == readable and not clipped:
            if not log_capped:
                return header + body, None, False, readable
            return summary, None, True, readable
        next_read = {'file': rel_log, 'start_line': max(1, kept_start - 9), 'end_line': min(readable, kept_end + 30)}
        return summary, next_read, True, readable

    if readable <= head_n + tail_n:
        joined_len = total_chars + max(0, readable - 1)
        prefix = f'{header}[第 1–{readable} 行]\n'
        notice = f'\n...[日志已截断，{hint}]'
        if len(prefix) + joined_len + len(notice) <= MAX_SUMMARY_CHARS:
            return prefix + '\n'.join(v[0] for v in head_views) + notice, None, True, readable
        notice = f'\n...[内容已截断，{hint}]...\n'
        budget = MAX_SUMMARY_CHARS - len(prefix) - len(notice)
        half = budget // 2
        summary = prefix + _joined_prefix(head_views, half) + notice + _joined_suffix(head_views, budget - half)
        next_read = {'file': rel_log, 'start_line': 1, 'end_line': readable}
        return summary, next_read, True, readable

    head_slice = head_views[:head_n]
    tail_slice = list(tail_views)
    head_total_len = sum(v[2] for v in head_slice) + max(0, len(head_slice) - 1)
    tail_total_len = sum(v[2] for v in tail_slice) + max(0, len(tail_slice) - 1)
    prefix = f'{header}[第 1–{head_n} 行]\n'
    notice = (
        f'\n...[已省略 {readable - head_n - tail_n} 行，{hint}]...\n'
        f'[第 {readable - tail_n + 1}–{readable} 行]\n'
    )
    budget = MAX_SUMMARY_CHARS - len(prefix) - len(notice)
    head_len_out = min(head_total_len, max(budget // 2, budget - tail_total_len))
    tail_len_out = min(tail_total_len, max(0, budget - head_len_out))
    head_clipped = head_len_out < head_total_len
    tail_clipped = tail_len_out < tail_total_len
    summary = prefix + _joined_prefix(head_slice, head_len_out) + notice + _joined_suffix(tail_slice, tail_len_out)
    nr_start = 1 if head_clipped else head_n + 1
    nr_max_end = readable if tail_clipped else readable - tail_n
    nr_end = min(nr_max_end, nr_start + 119)
    next_read = {'file': rel_log, 'start_line': nr_start, 'end_line': nr_end}
    return summary, next_read, True, readable


def _incomplete_utf8_tail_len(chunk: bytes) -> int:
    """Return length (1..3) of a genuine trailing incomplete UTF-8 sequence, or 0."""
    n = len(chunk)
    if n == 0:
        return 0
    cont = 0
    while cont < 3 and cont < n and 0x80 <= chunk[n - 1 - cont] <= 0xBF:
        cont += 1
    if cont >= 3 or cont == n:
        return 0
    lead_idx = n - 1 - cont
    tail = chunk[lead_idx:]
    b0 = tail[0]
    tlen = len(tail)
    if 0xC2 <= b0 <= 0xDF:
        return tlen if tlen < 2 else 0
    if 0xE0 <= b0 <= 0xEF:
        if tlen >= 3:
            return 0
        if tlen == 2:
            b1 = tail[1]
            if (b0 == 0xE0 and b1 < 0xA0) or (b0 == 0xED and b1 > 0x9F):
                return 0
        return tlen
    if 0xF0 <= b0 <= 0xF4:
        if tlen >= 4:
            return 0
        if tlen >= 2:
            b1 = tail[1]
            if (b0 == 0xF0 and b1 < 0x90) or (b0 == 0xF4 and b1 > 0x8F):
                return 0
        return tlen
    return 0


def _safe_utf8_prefix(chunk: bytes) -> bytes:
    """Trim a genuine trailing incomplete UTF-8 sequence (1..3 bytes) so boundaries stay aligned."""
    tail_len = _incomplete_utf8_tail_len(chunk)
    return chunk[:-tail_len] if tail_len else chunk


def _decode_utf8_slice(data: bytes, max_chars: int) -> tuple[str, int]:
    """Decode up to max_chars with errors='replace', returning (text, raw_bytes_consumed)."""
    limit = max(1, int(max_chars))
    try:
        text = data.decode('utf-8')
        if len(text) <= limit:
            return text, len(data)
        text = text[:limit]
        return text, len(text.encode('utf-8'))
    except UnicodeDecodeError:
        pass
    full_text = data.decode('utf-8', errors='replace')
    if len(full_text) <= limit:
        return full_text, len(data)
    mv = memoryview(data)
    pos = 0
    n = len(data)
    chars = 0
    parts: list[str] = []
    while pos < n and chars < limit:
        try:
            chunk, _ = codecs.utf_8_decode(mv[pos:], 'strict', True)
        except UnicodeDecodeError as exc:
            if exc.start > 0:
                valid, _ = codecs.utf_8_decode(mv[pos:pos + exc.start], 'strict', True)
                rem = limit - chars
                if len(valid) > rem:
                    take = valid[:rem]
                    parts.append(take)
                    pos += len(take.encode('utf-8'))
                    chars += rem
                    break
                parts.append(valid)
                chars += len(valid)
                pos += exc.start
            if chars < limit:
                parts.append('\ufffd')
                chars += 1
                pos += max(1, exc.end - exc.start)
        else:
            rem = limit - chars
            if len(chunk) > rem:
                take = chunk[:rem]
                parts.append(take)
                pos += len(take.encode('utf-8'))
                chars += rem
            else:
                parts.append(chunk)
                pos = n
                chars += len(chunk)
            break
    return ''.join(parts), pos


def _empty_log_slice() -> dict:
    return {
        'total_lines': 0,
        'start_line': 0,
        'end_line': 0,
        'partial': False,
        'has_more': False,
        'next_cursor': make_cursor(0, 1),
        'content': '',
    }


def _clamp_log_entry(line_num: int, raw: bytes, max_chars: int, *, strip_eol: bool = True) -> tuple[str, int]:
    prefix = f'{line_num}: '
    if max_chars <= len(prefix):
        return prefix[:max_chars], 0
    limit = max_chars - len(prefix)
    raw_body = raw.removesuffix(b'\n').rstrip(b'\r') if strip_eol else raw
    if len(raw_body) > limit * 4 + 4:
        raw_body = _safe_utf8_prefix(raw_body[:limit * 4 + 4])
    text, consumed = _decode_utf8_slice(raw_body, limit)
    return prefix + text, consumed


def _read_log_range(f, start_line: int, end_line: int, max_chars: int) -> dict:
    max_chars = max(1, int(max_chars))
    byte_limit = MAX_SUMMARY_BYTES
    stream_state = {'bytes_read': 0, 'bytes_capped': False, 'has_trailing_nl': False}
    raw_cap = max_chars * 4 + 8
    text_cap = max_chars + 1

    out_lines: list[str] = []
    total = 0
    chars = 0
    actual_end = 0
    byte_pos = 0
    last_emitted_nl = True
    single_line_clamped = False
    collecting_done = False
    last_line_rec: tuple[int, bytes, int, bool, str, bool] | None = None

    raw_parts: list[bytes] = []
    raw_kept = 0
    text_parts: list[str] = []
    text_kept = 0
    text_overflow = False

    def on_piece(raw_seg: bytes) -> None:
        nonlocal raw_kept, text_kept, text_overflow
        if collecting_done:
            return
        if raw_kept < raw_cap:
            take_b = raw_seg[:raw_cap - raw_kept]
            raw_parts.append(take_b)
            raw_kept += len(take_b)
        seg = raw_seg.decode('utf-8', errors='replace')
        if not seg:
            return
        if text_kept < text_cap:
            take_s = seg[:text_cap - text_kept]
            text_parts.append(take_s)
            text_kept += len(take_s)
            if len(seg) > len(take_s) or text_kept > max_chars:
                text_overflow = True
        else:
            text_overflow = True

    def emit_record(line_num: int, rec: tuple[int, bytes, int, bool, str, bool]) -> None:
        nonlocal chars, actual_end, byte_pos, last_emitted_nl, single_line_clamped, collecting_done
        line_start, raw_prefix, raw_len, ended_nl, text_prefix, line_overflow = rec
        entry = f'{line_num}: {text_prefix}'
        if not out_lines:
            if line_overflow or len(entry) > max_chars:
                clamped, consumed = _clamp_log_entry(line_num, raw_prefix, max_chars, strip_eol=False)
                out_lines.append(clamped)
                actual_end = line_num
                byte_pos = line_start + consumed
                last_emitted_nl = False
                single_line_clamped = True
                collecting_done = True
                return
        elif line_overflow or chars + len(entry) > max_chars:
            collecting_done = True
            return
        out_lines.append(entry)
        chars += len(entry) + 1
        actual_end = line_num
        byte_pos = line_start + raw_len + (1 if ended_nl else 0)
        last_emitted_nl = ended_nl
        if end_line > 0 and line_num >= end_line:
            collecting_done = True

    def on_end(line_start: int, raw_len: int, ended_nl: bool) -> None:
        nonlocal total, last_line_rec, raw_kept, text_kept, text_overflow
        total += 1
        if not collecting_done:
            rec = (
                line_start,
                b''.join(raw_parts),
                raw_len,
                ended_nl,
                ''.join(text_parts),
                text_overflow,
            )
            if total < start_line:
                last_line_rec = rec
            else:
                last_line_rec = None
                emit_record(total, rec)
        raw_parts.clear()
        raw_kept = 0
        text_parts.clear()
        text_kept = 0
        text_overflow = False

    _stream_capped_lines(f, byte_limit, stream_state, on_piece, on_end)
    bytes_capped = stream_state['bytes_capped']
    total_bytes = stream_state['bytes_read']
    if total == 0:
        result = _empty_log_slice()
        if bytes_capped:
            result.update(truncated=True, has_more=True)
        return result

    if not out_lines and last_line_rec is not None:
        # A range starting past EOF still returns the final line.
        start_line = end_line = total
        emit_record(total, last_line_rec)

    partial = single_line_clamped or not last_emitted_nl
    return {
        'total_lines': total,
        'start_line': start_line,
        'end_line': actual_end,
        'partial': partial,
        'has_more': single_line_clamped or actual_end < total or byte_pos < total_bytes or bytes_capped,
        **({'truncated': True} if single_line_clamped or bytes_capped else {}),
        'next_cursor': make_cursor(byte_pos, actual_end + (0 if partial else 1)),
        'content': '\n'.join(out_lines),
    }


def read_log_slice(
    log_path: Path,
    *,
    start_line: int = 0,
    end_line: int = 0,
    search: str = '',
    context_lines: int = 3,
    max_chars: int = 4000,
    cursor: str = '',
) -> dict:
    """Line-range, literal-search, or exact byte-offset cursor reader (handles live partial lines)."""
    try:
        with _open_regular_log(log_path) as f:
            return _read_log_slice(f, start_line, end_line, search, context_lines, max_chars, cursor)
    except (OSError, ValueError) as exc:
        return {'error': 'log_unavailable', 'message': f'无法读取日志 {log_path.name}。{exc}'}


def _read_log_slice(f, start_line, end_line, search, context_lines, max_chars, cursor):
    max_chars = max(1, int(max_chars))
    if cursor:
        max_chars = min(max_chars, max(1, MAX_SUMMARY_BYTES // 4))
        parsed = parse_cursor(cursor)
        if parsed is None:
            return {'error': 'invalid_cursor', 'message': f'无效游标格式 (应为 b:<offset>:<line>): {cursor}'}
        byte_off, start_ln = parsed
        read_limit = max(64, max_chars) * 4
        total_bytes = os.fstat(f.fileno()).st_size
        if byte_off > total_bytes:
            return {'error': 'invalid_cursor', 'message': f'游标偏移 {byte_off} 超出文件大小 {total_bytes}'}
        if byte_off == total_bytes:
            return {
                'byte_offset': byte_off,
                'next_offset': byte_off,
                'total_bytes': total_bytes,
                'partial': False,
                'has_more': False,
                'next_cursor': make_cursor(byte_off, start_ln),
                'content': '',
            }
        f.seek(byte_off)
        raw_chunk = f.read(read_limit)
        total_bytes = max(os.fstat(f.fileno()).st_size, byte_off + len(raw_chunk))
        at_eof = (not raw_chunk) or (byte_off + len(raw_chunk) >= total_bytes)
        tail_len = _incomplete_utf8_tail_len(raw_chunk)
        usable = raw_chunk[:-tail_len] if tail_len else raw_chunk
        if not usable:
            return {
                'byte_offset': byte_off,
                'next_offset': byte_off,
                'total_bytes': total_bytes,
                'start_line': start_ln,
                'end_line': start_ln,
                'partial': False,
                'has_more': not at_eof,
                'next_cursor': make_cursor(byte_off, start_ln),
                'content': '',
            }
        text, consumed = _decode_utf8_slice(usable, max_chars)
        next_off = byte_off + consumed
        partial = bool(text) and not text.endswith('\n')
        newlines = text.count('\n')
        next_ln = start_ln + newlines
        end_ln = start_ln + newlines - (1 if (newlines > 0 and not partial) else 0)
        has_more = (next_off < total_bytes) and not (at_eof and consumed == len(usable) and tail_len > 0)
        return {
            'byte_offset': byte_off,
            'next_offset': next_off,
            'total_bytes': total_bytes,
            'start_line': start_ln,
            'end_line': end_ln,
            'partial': partial,
            'has_more': has_more,
            'next_cursor': make_cursor(next_off, next_ln),
            'content': text,
        }

    if not search and start_line > 0:
        return _read_log_range(f, start_line, end_line, max_chars)

    if search:
        return _search_log_stream(f, search, context_lines, max_chars)

    return _read_log_default_stream(f, max_chars)


def _search_log_stream(f, search: str, context_lines: int, max_chars: int) -> dict:
    needle = search.lower()
    needle_overlap = max(len(needle) * 2, 64)
    ctx = max(0, min(int(context_lines), 20))
    byte_limit = MAX_SUMMARY_BYTES
    stream_state = {'bytes_read': 0, 'bytes_capped': False, 'has_trailing_nl': False}

    before_buf: deque[tuple[int, str]] = deque(maxlen=ctx) if ctx > 0 else deque(maxlen=0)
    out_lines: list[str] = []
    chars = 0
    last_emitted = -2
    after_remaining = 0
    content_full = False
    budget_trimmed = False
    matches = 0
    total = 0

    prefix_parts: list[str] = []
    prefix_len = 0
    prefix_cap = max_chars + 1
    line_matched = False
    search_tail = ''

    def emit_line(idx: int, text_prefix: str) -> bool:
        nonlocal chars, last_emitted, content_full
        if content_full or idx <= last_emitted:
            return False
        sep = '---\n' if last_emitted >= 0 and idx > last_emitted + 1 else ''
        entry = f'{sep}{idx + 1}: {text_prefix}'
        if chars + len(entry) > max_chars:
            if not out_lines:
                out_lines.append(entry[:max_chars])
            content_full = True
            before_buf.clear()
            return False
        out_lines.append(entry)
        chars += len(entry) + 1
        last_emitted = idx
        return True

    def emit_match_with_context(idx: int, line_prefix: str) -> None:
        nonlocal content_full, budget_trimmed
        match_body = f'{idx + 1}: {line_prefix}'
        match_sep = '---\n' if last_emitted >= 0 and idx > last_emitted + 1 else ''
        if out_lines and chars + len(match_sep) + len(match_body) > max_chars:
            content_full = True
            before_buf.clear()
            return
        candidates = [(b_idx, b_text) for b_idx, b_text in before_buf if b_idx > last_emitted]
        before_buf.clear()
        kept_ctx: list[tuple[int, str]] = []
        if candidates and chars + len(match_body) < max_chars:
            # Reserve budget for the matching line first, then include closest preceding context.
            used = len(match_body)
            for b_idx, b_text in reversed(candidates):
                b_body = f'{b_idx + 1}: {b_text}'
                lead_sep_len = 4 if (last_emitted >= 0 and b_idx > last_emitted + 1) else 0
                if chars + lead_sep_len + len(b_body) + 1 + used <= max_chars:
                    kept_ctx.append((b_idx, b_text))
                    used += len(b_body) + 1
                else:
                    break
            kept_ctx.reverse()
        if len(kept_ctx) < len(candidates):
            budget_trimmed = True
        for b_idx, b_text in kept_ctx:
            emit_line(b_idx, b_text)
        emit_line(idx, line_prefix)

    def on_piece(raw_seg: bytes) -> None:
        nonlocal prefix_len, line_matched, search_tail
        seg = raw_seg.decode('utf-8', errors='replace')
        if not seg:
            return
        if not content_full and prefix_len < prefix_cap:
            take = seg[:prefix_cap - prefix_len]
            prefix_parts.append(take)
            prefix_len += len(take)
        if not line_matched:
            window = (search_tail + seg) if search_tail else seg
            if needle in window.lower():
                line_matched = True
                search_tail = ''
            else:
                search_tail = window[-needle_overlap:]

    def on_end(_line_start: int, _raw_len: int, _ended_nl: bool) -> None:
        nonlocal total, matches, after_remaining, prefix_len, line_matched, search_tail
        idx = total
        total += 1
        line_prefix = ''.join(prefix_parts) if not content_full else ''
        if line_matched:
            matches += 1
            if not content_full:
                emit_match_with_context(idx, line_prefix)
                after_remaining = ctx
        elif not content_full:
            if after_remaining > 0:
                emit_line(idx, line_prefix)
                after_remaining -= 1
            elif ctx > 0:
                before_buf.append((idx, line_prefix))

        prefix_parts.clear()
        prefix_len = 0
        line_matched = False
        search_tail = ''

    _stream_capped_lines(f, byte_limit, stream_state, on_piece, on_end)
    bytes_capped = stream_state['bytes_capped']
    if stream_state['bytes_read'] == 0:
        result = _empty_log_slice()
        if bytes_capped:
            result.update(truncated=True, has_more=True)
        return result
    if not matches:
        return {
            'total_lines': total,
            'search': search,
            'matches': 0,
            'content': '',
            'has_more': bytes_capped,
            'truncated': bytes_capped,
        }
    truncated = content_full or budget_trimmed or bytes_capped
    return {
        'total_lines': total,
        'search': search,
        'matches': matches,
        'truncated': truncated,
        'has_more': truncated,
        'content': '\n'.join(out_lines),
    }


def _read_log_default_stream(f, max_chars: int) -> dict:
    byte_limit = MAX_SUMMARY_BYTES
    stream_state = {'bytes_read': 0, 'bytes_capped': False, 'has_trailing_nl': False}
    raw_cap = max_chars * 4 + 8
    text_cap = max_chars + 1

    total = 0
    recent: deque[tuple[int, tuple[int, bytes, int, bool, str, bool]]] = deque(maxlen=60)
    anchor: int | None = None
    anchor_start = 0
    anchor_end_target = 0
    anchor_window: list[tuple[int, bytes, int, bool, str, bool]] = []

    raw_parts: list[bytes] = []
    raw_kept = 0
    text_parts: list[str] = []
    text_kept = 0
    text_overflow = False
    err_state = [False, '', False]

    def on_piece(raw_seg: bytes) -> None:
        nonlocal raw_kept, text_kept, text_overflow
        if raw_kept < raw_cap:
            take_b = raw_seg[:raw_cap - raw_kept]
            raw_parts.append(take_b)
            raw_kept += len(take_b)
        seg = raw_seg.decode('utf-8', errors='replace')
        if not seg:
            return
        if text_kept < text_cap:
            take_s = seg[:text_cap - text_kept]
            text_parts.append(take_s)
            text_kept += len(take_s)
            if len(seg) > len(take_s) or text_kept > max_chars:
                text_overflow = True
        else:
            text_overflow = True
        _error_anchor_feed(err_state, seg, final=False)

    def on_end(line_start: int, raw_len: int, ended_nl: bool) -> None:
        nonlocal total, anchor, anchor_start, anchor_end_target, anchor_window
        nonlocal raw_kept, text_kept, text_overflow
        idx = total
        total += 1
        if err_state[1]:
            _error_anchor_feed(err_state, '', final=True)
        entry_rec = (
            line_start,
            b''.join(raw_parts),
            raw_len,
            ended_nl,
            ''.join(text_parts),
            text_overflow,
        )
        recent.append((idx, entry_rec))
        if err_state[0]:
            anchor = idx
            anchor_start = max(0, idx - 10)
            anchor_end_target = idx + 50
            anchor_window = [rec for i, rec in recent if i >= anchor_start]
        elif anchor is not None and idx < anchor_end_target:
            anchor_window.append(entry_rec)

        raw_parts.clear()
        raw_kept = 0
        text_parts.clear()
        text_kept = 0
        text_overflow = False
        err_state[0] = False
        err_state[1] = ''
        err_state[2] = False

    _stream_capped_lines(f, byte_limit, stream_state, on_piece, on_end)
    bytes_capped = stream_state['bytes_capped']
    if stream_state['bytes_read'] == 0:
        result = _empty_log_slice()
        if bytes_capped:
            result.update(truncated=True, has_more=True)
        return result

    file_size = max(os.fstat(f.fileno()).st_size, byte_limit + 1) if bytes_capped else stream_state['bytes_read']
    has_trailing_nl = stream_state['has_trailing_nl']
    if anchor is not None:
        start_idx = anchor_start
        window = anchor_window
    else:
        start_idx = max(0, total - 60)
        window = [rec for _, rec in recent]

    out_lines: list[str] = []
    actual_start = start_idx + 1
    actual_end = start_idx
    byte_pos = window[0][0]
    single_line_clamped = False
    if anchor is not None:
        # Expand symmetrically around the error anchor (like summarize_log) so oversized
        # preceding lines can never crowd out the anchor itself.
        pivot_off = anchor - start_idx
        pivot_rec = window[pivot_off]
        pivot_entry = f'{anchor + 1}: {pivot_rec[4]}'
        if pivot_rec[5] or len(pivot_entry) > max_chars:
            entry, consumed = _clamp_log_entry(anchor + 1, pivot_rec[1], max_chars, strip_eol=False)
            out_lines.append(entry)
            actual_start = actual_end = anchor + 1
            byte_pos = pivot_rec[0] + consumed
            single_line_clamped = True
        else:
            kept_start = pivot_off
            kept_end = pivot_off + 1
            remaining = max_chars - len(pivot_entry)
            before_budget = remaining // 3

            def entry_cost(off: int) -> int:
                rec = window[off]
                if rec[5]:
                    return max_chars + 1
                return len(f'{start_idx + off + 1}: {rec[4]}') + 1

            while kept_start > 0 or kept_end < len(window):
                left = entry_cost(kept_start - 1) if kept_start > 0 else remaining + 1
                right = entry_cost(kept_end) if kept_end < len(window) else remaining + 1
                if left <= remaining and (left <= before_budget or right > remaining):
                    kept_start -= 1
                    remaining -= left
                    before_budget -= left
                elif right <= remaining:
                    kept_end += 1
                    remaining -= right
                else:
                    break
            out_lines = [f'{start_idx + off + 1}: {window[off][4]}' for off in range(kept_start, kept_end)]
            actual_start = start_idx + kept_start + 1
            actual_end = start_idx + kept_end
            last_rec = window[kept_end - 1]
            byte_pos = last_rec[0] + last_rec[2] + (1 if last_rec[3] else 0)
    else:
        chars = 0
        for offset, (line_start, raw_prefix, raw_len, ended_nl, text_prefix, line_overflow) in enumerate(window):
            idx = start_idx + offset
            entry = f'{idx + 1}: {text_prefix}'
            if not out_lines and (line_overflow or len(entry) > max_chars):
                entry, consumed = _clamp_log_entry(idx + 1, raw_prefix, max_chars, strip_eol=False)
                out_lines.append(entry)
                actual_end = idx + 1
                byte_pos = line_start + consumed
                single_line_clamped = True
                break
            if line_overflow or chars + len(entry) > max_chars:
                break
            out_lines.append(entry)
            chars += len(entry) + 1
            actual_end = idx + 1
            byte_pos = line_start + raw_len + (1 if ended_nl else 0)
    partial = single_line_clamped or (actual_end == total and not has_trailing_nl)
    return {
        'total_lines': total,
        'start_line': actual_start,
        'end_line': actual_end,
        'partial': partial,
        'has_more': single_line_clamped or byte_pos < file_size,
        **({'truncated': True} if single_line_clamped or bytes_capped else {}),
        'next_cursor': make_cursor(byte_pos, actual_end + (0 if partial else 1)),
        'content': '\n'.join(out_lines),
    }
