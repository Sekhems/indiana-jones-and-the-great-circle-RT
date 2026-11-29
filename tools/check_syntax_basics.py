#!/usr/bin/env python3
"""Catches, without MSVC, the two C++ mistakes that reached the user's build.

Why this exists
---------------
A v32 build failed with:

    error C2065: 'nWords': undeclared identifier
    error C2001: newline in string literal

The first was a block that used a variable declared further down the same function
(C++ needs the declaration first, and MSVC reports only the use). The second was a
string literal wrapped across two lines by an edit, which is a syntax error with a
very unhelpful message ("missing ')' before identifier").

Both are cheap to catch mechanically in the exact file that gets compiled, and both
cost a full rebuild-and-upload round trip when they do not get caught. This script
is not a compiler: it checks the two classes of mistake that have actually happened,
plus the usual balance of braces, parentheses and string literals.

  * string and character literals never span a line (outside comments),
  * every brace, parenthesis and bracket balances across the whole file,
  * a small list of locals is declared before the first line that uses it - the
    v32 variable (`nWords` in vkCreateShaderModule) is one entry in that list.

Run: python3 tools/check_syntax_basics.py     (exit 0 = nothing found)
"""

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SOURCE = ROOT / 'dllmain.cpp'

# (function marker, variable, why it is easy to get wrong)
ORDERED_DECLS = [
    ('vkCreateShaderModule(VkDevice device',
     'nWords',
     'declared after the BlankShader block but used inside it'),
    ('vkCreateShaderModule(VkDevice device',
     'code',
     'declared after the BlankShader block but used inside it'),
]


def scan_literals(lines):
    """Yields (line number, problem) for literals that span a line or never close."""
    problems = []
    in_block_comment = False
    for n, raw in enumerate(lines, start=1):
        line = raw
        i = 0
        while i < len(line):
            two = line[i:i + 2]
            if in_block_comment:
                end = line.find('*/', i)
                if end < 0:
                    i = len(line)
                    continue
                in_block_comment = False
                i = end + 2
                continue
            if two == '//':
                break
            if two == '/*':
                in_block_comment = True
                i += 2
                continue
            ch = line[i]
            if ch == '"':
                # raw string R"(...)" is not used in this file; a plain scan is enough.
                j = i + 1
                closed = False
                while j < len(line):
                    if line[j] == '\\':
                        j += 2
                        continue
                    if line[j] == '"':
                        closed = True
                        break
                    j += 1
                if not closed:
                    problems.append((n, 'string literal is not closed on this line '
                                        '(a literal must not span lines)'))
                    break
                i = j + 1
                continue
            if ch == "'":
                j = i + 1
                closed = False
                while j < len(line):
                    if line[j] == '\\':
                        j += 2
                        continue
                    if line[j] == "'":
                        closed = True
                        break
                    j += 1
                if not closed:
                    problems.append((n, "character literal is not closed on this line"))
                    break
                i = j + 1
                continue
            i += 1
    if in_block_comment:
        problems.append((len(lines), 'a /* comment is never closed'))
    return problems


def strip_code(lines):
    """The file with comments and literal contents blanked out, for brace counting."""
    out = []
    in_block = False
    for line in lines:
        res = []
        i = 0
        while i < len(line):
            two = line[i:i + 2]
            if in_block:
                end = line.find('*/', i)
                if end < 0:
                    i = len(line)
                    continue
                in_block = False
                i = end + 2
                continue
            if two == '//':
                break
            if two == '/*':
                in_block = True
                i += 2
                continue
            ch = line[i]
            if ch in '"\'':
                quote = ch
                i += 1
                while i < len(line):
                    if line[i] == '\\':
                        i += 2
                        continue
                    if line[i] == quote:
                        i += 1
                        break
                    i += 1
                res.append(' ')
                continue
            res.append(ch)
            i += 1
        out.append(''.join(res))
    return out


def check_balance(code_lines):
    problems = []
    pairs = {'}': '{', ')': '(', ']': '['}
    stack = []
    for n, line in enumerate(code_lines, start=1):
        for ch in line:
            if ch in '{([':
                stack.append((ch, n))
            elif ch in '})]':
                if not stack:
                    problems.append((n, "closing '%s' with nothing open" % ch))
                    continue
                top, top_line = stack.pop()
                if top != pairs[ch]:
                    problems.append((n, "'%s' closes '%s' opened on line %d" % (ch, top, top_line)))
    for ch, n in stack:
        problems.append((n, "'%s' is never closed" % ch))
    return problems


def check_declaration_order(code_lines):
    problems = []
    for marker, var, why in ORDERED_DECLS:
        start = next((i for i, l in enumerate(code_lines) if marker in l), None)
        if start is None:
            continue
        # end of the function: the next top-level closing brace at column 0
        end = next((i for i in range(start + 1, len(code_lines))
                    if code_lines[i].startswith('}')), len(code_lines))
        # a declaration looks like "type var " / "type var=" / "type var;" / "type var,"
        declare = re.compile(r'(?:^|[\s(,;])(?:[A-Za-z_][\w:<>]*[\s*&]+)+'
                             + re.escape(var) + r'\s*(?:=|;|,|\))')
        decl_line = None
        for i in range(start, end):
            line = code_lines[i]
            if declare.search(line) and not re.search(r'\b' + re.escape(var) + r'\s*==', line):
                decl_line = i
                break
        if decl_line is None:
            continue
        for i in range(start, decl_line):
            if re.search(r'\b' + re.escape(var) + r'\b', code_lines[i]):
                problems.append((i + 1, "'%s' is used here but declared on line %d (%s)"
                                 % (var, decl_line + 1, why)))
                break
    return problems


def check_global_declaration_order(code_lines):
    """Every `g_...` global must be declared before the line that uses it.

    This is the failure that produced the v35 build error: a counter was added next to
    its siblings a thousand lines below the rewrite that increments it, and MSVC stopped
    with "undeclared identifier" while every offline test passed - the fixture harness
    declares its own stand-in, so it never saw the real file's order at all.

    Only names defined exactly once are checked. C++ needs a declaration (not
    necessarily the definition) before use, so a name defined twice is reported by the
    namespace-scope check instead, and an explicit `extern` forward declaration counts
    as "declared" here - that is exactly what it is for.
    """
    decl = re.compile(r'^\s{0,8}(?:static\s+)?(?:volatile\s+)?(?:LONG|DWORD|int|bool|float|double|'
                      r'unsigned|uint32_t|uint64_t|size_t|std::\w+)\b[^;(]*?\b(g_\w+)\s*(?:=|;|\{|\(|\[)')
    first_decl = {}
    multiple = set()
    for i, line in enumerate(code_lines):
        m = decl.match(line)
        if not m:
            continue
        name = m.group(1)
        if name in first_decl:
            multiple.add(name)
        else:
            first_decl[name] = i
    problems = []
    for name, at in first_decl.items():
        if name in multiple:
            continue
        for i in range(at):
            line = code_lines[i]
            if not re.search(r'\b' + re.escape(name) + r'\b', line):
                continue
            # "extern volatile LONG g_x;" is a declaration, which is all C++ asks for.
            if re.search(r'\bextern\b', line):
                break
            problems.append((i + 1, "'%s' is used here but declared on line %d"
                                    % (name, at + 1)))
            break
    return problems


def check_hex_escapes(code):
    """`\\x22` followed by a hex digit letter is a build error in MSVC (C7744).

    A hex escape consumes as many hex digits as it can, so "\\x22a" is parsed as one
    escape with three digits and lands outside the range of a char - the build stops on a
    line that looks perfectly fine. The v44 build notes hit exactly this ("\\x22a surface"),
    which is why every note string here uses \\" instead of \\x22 for a quote.
    """
    problems = []
    for n, line in enumerate(code, 1):
        for m in re.finditer(r'\\x([0-9a-fA-F]{2})([0-9a-fA-F])', line):
            problems.append((n, 'escape sequence "\\x%s" is out of range: the hex escape '
                                'swallows the next letter (use \\" for a quote)' % m.group(0)[2:]))
    return problems


def main() -> int:
    text = SOURCE.read_bytes().decode('utf-8')
    lines = [l.rstrip('\r') for l in text.split('\n')]
    problems = []
    problems += scan_literals(lines)
    code = strip_code(lines)
    problems += check_balance(code)
    problems += check_declaration_order(code)
    problems += check_global_declaration_order(code)
    problems += check_hex_escapes(code)


    if problems:
        seen = set()
        for n, msg in sorted(problems):
            if (n, msg) in seen:
                continue
            seen.add((n, msg))
            print('FAIL: dllmain.cpp(%d): %s' % (n, msg))
        print('%d problem(s) that MSVC would report as a build error' % len(seen))
        return 1
    print('OK: no unclosed literals, all braces/parentheses balance, no global is used '
          'before it is declared, and the known declare-before-use cases in '
          'vkCreateShaderModule are in order')
    return 0


if __name__ == '__main__':
    sys.exit(main())
