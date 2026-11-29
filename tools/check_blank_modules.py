#!/usr/bin/env python3
"""Checks the two hand-written SPIR-V modules that BlankShader substitutes.

Why this exists
---------------
`kBlankFragmentModule` ("paint it pink") and `kDiscardFragmentModule` ("make it
disappear") are written by hand as hex word lists inside dllmain.cpp. A typo in
one of those numbers does not produce a C++ error: the module reaches the AMD
driver at shader-creation time and the driver either rejects it - the surface
quietly stays as it was, and the experiment is misread as "this shader is
innocent" - or, worse, faults inside the ICD. Both cost a game launch to find.

So the two modules are validated here, offline, the way a driver's front end
looks at them:

  * SPIR-V magic, schema word 0, whole number of words,
  * every instruction's word count fits and matches the opcode's arity,
  * every id is inside the id bound and defined exactly once,
  * every id is defined before it is used (entry points excepted: their function
    and interface ids are forward references by design),
  * an unknown opcode is an error, not a shrug - a checker that ignores what it
    does not understand cannot vouch for the module,
  * exactly one entry point, model Fragment (4); the pink module writes a
    Location 0 output, the discard module contains OpKill and no output.

Run: python3 tools/check_blank_modules.py     (exit 0 = both modules are sound)
"""

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SOURCE = ROOT / 'dllmain.cpp'

# opcode -> (minimum word count, positions that must be ids)
# A word count above the minimum is only accepted where the opcode is variadic
# (declared in VARIADIC_IDS); otherwise the exact count is enforced.
# Position numbers count operands only (the first operand is 0); the result type
# and result id, where an opcode has them, are operands 0 and 1.
OP_SPEC = {
    17:  ({2}, set()),                 # OpCapability        <cap>
    14:  ({3}, set()),                 # OpMemoryModel       <addressing> <memory>
    15:  ({5}, {1}),                   # OpEntryPoint        <model> <func> <name...> [ifs...]
    16:  ({3}, {0}),                   # OpExecutionMode     <entry> <mode> <literals...>
    71:  ({4}, {0}),                   # OpDecorate          <target> <decoration> <literals...>
    19:  ({2}, set()),                 # OpTypeVoid          <result>
    33:  ({3}, {0, 1}),                # OpTypeFunction      <result> <return> <params...>
    22:  ({3}, set()),                 # OpTypeFloat         <result> <width>
    23:  ({4}, {1}),                   # OpTypeVector        <result> <component type> <count>
    32:  ({4}, {2}),                   # OpTypePointer       <result> <storage class> <type>
    59:  ({4}, {0}),                   # OpVariable          <type> <result> <storage class>
    43:  ({4}, {0}),                   # OpConstant          <type> <result> <value...>
    44:  ({4}, set()),                 # OpConstantComposite <type> <result> <parts...>
    80:  ({5}, set()),                 # OpCompositeConstruct<type> <result> <parts...>
    62:  ({3}, {0, 1}),                # OpStore             <pointer> <object>
    54:  ({5}, {0, 1, 3}),             # OpFunction          <type> <result> <control> <functype>
    248: ({2}, set()),                 # OpLabel             <result>
    252: ({1}, set()),                 # OpKill
    253: ({1}, set()),                 # OpReturn
    56:  ({1}, set()),                 # OpFunctionEnd
}

# opcode -> operand position holding the result id
RESULT_AT = {19: 0, 33: 0, 22: 0, 23: 0, 32: 0, 59: 1, 43: 1, 44: 1, 80: 1, 54: 1, 248: 0}
# opcodes whose id operands are forward references and therefore not "used before defined"
# OpExecutionMode and OpDecorate name a target that is defined later in the module
# (a type, a variable, an entry-point function) - legal, and the two modules rely on it.
FORWARD_OK = {15, 16, 71}
# operands that are ids but are also allowed to appear in a variadic tail
VARIADIC_IDS = {33, 44, 80, 15}   # OpConstant is NOT here: its tail is literal values


def extract_words(name: str):
    text = SOURCE.read_bytes().decode('utf-8')
    try:
        start = text.index('static const uint32_t %s[] = {' % name)
    except ValueError:
        return None
    end = text.index('};', start)
    return [int(x, 16) for x in re.findall(r'0x([0-9A-Fa-f]+)u', text[start:end])]


def check(name: str, want_model: int, want_kill: bool, want_output: bool):
    problems = []
    w = extract_words(name)
    if w is None:
        return ['%s: not found in dllmain.cpp' % name]
    if len(w) < 5:
        return ['%s: shorter than a SPIR-V header' % name]
    if w[0] != 0x07230203:
        problems.append('%s: magic is 0x%08X, not SPIR-V' % (name, w[0]))
    if w[4] != 0:
        problems.append('%s: schema word is %d, must be 0' % (name, w[4]))
    bound = w[3]
    defined, entry_models, has_kill, output_locations = set(), [], False, []
    i = 5
    while i < len(w):
        wc, op = w[i] >> 16, w[i] & 0xFFFF
        if wc == 0:
            problems.append('%s: zero word count at word %d' % (name, i))
            break
        if i + wc > len(w):
            problems.append('%s: instruction at word %d claims %d words, module ends at %d'
                            % (name, i, wc, len(w)))
            break
        operands = w[i + 1:i + wc]
        spec = OP_SPEC.get(op)
        if spec is None:
            problems.append('%s: opcode %d (word %d) is not one this checker models - '
                            'extend OP_SPEC before trusting the module' % (name, op, i))
            i += wc
            continue
        min_wc = min(spec[0])
        id_positions = spec[1]
        if wc != min_wc and (wc < min_wc or op not in VARIADIC_IDS):
            problems.append('%s: op %d has %d words, expected %s (word %d)'
                            % (name, op, wc, ('%d' % min_wc) if op not in VARIADIC_IDS
                               else 'at least %d' % min_wc, i))
        if op == 15:
            if len(operands) >= 1:
                entry_models.append(operands[0])
        elif op == 17:
            pass
        elif op == 252:
            has_kill = True
        elif op == 71 and len(operands) >= 3 and operands[1] == 30:      # Location
            output_locations.append(operands[2])
        # ids: inside the bound, defined once, defined before use
        positions = set(id_positions)
        if op in VARIADIC_IDS:
            positions |= set(range(2, len(operands)))
        if op == 15:
            # <model> <function id> <name: literal words> <interface ids...>
            # The name ends at the first word that contains a zero byte.
            positions = {1}
            for pos in range(2, len(operands)):
                word = operands[pos]
                if any((word >> shift) & 0xFF == 0 for shift in (0, 8, 16, 24)):
                    positions |= set(range(pos + 1, len(operands)))
                    break
        for pos in positions:
            if pos >= len(operands):
                problems.append('%s: op %d has no operand %d to be an id (word %d)'
                                % (name, op, pos, i))
                continue
            value = operands[pos]
            if value == 0 or value >= bound:
                problems.append('%s: op %d operand %d is id %d, outside the id bound %d (word %d)'
                                % (name, op, pos, value, bound, i))
        rid_at = RESULT_AT.get(op)
        if rid_at is not None and rid_at < len(operands):
            rid = operands[rid_at]
            if rid in defined:
                problems.append('%s: id %d defined twice (op %d at word %d)' % (name, rid, op, i))
            defined.add(rid)
        if op not in FORWARD_OK:
            for pos in positions:
                if rid_at is not None and pos == rid_at:
                    continue
                if pos >= len(operands):
                    continue
                value = operands[pos]
                if value and value < bound and value not in defined:
                    problems.append('%s: id %d used before it is defined (op %d at word %d)'
                                    % (name, value, op, i))
        i += wc
    if i != len(w):
        problems.append('%s: %d trailing word(s) after the last instruction' % (name, len(w) - i))
    if entry_models != [want_model]:
        problems.append('%s: entry point models %s, expected [%d (Fragment)]'
                        % (name, entry_models, want_model))
    if has_kill != want_kill:
        problems.append('%s: OpKill present=%s, expected %s' % (name, has_kill, want_kill))
    if bool(output_locations) != want_output:
        problems.append('%s: output Location decoration(s)=%s, expected %s'
                        % (name, output_locations, 'one' if want_output else 'none'))
    return problems


def main() -> int:
    failures = check('kBlankFragmentModule', 4, False, True)
    failures += check('kDiscardFragmentModule', 4, True, False)
    for f in failures:
        print('FAIL: ' + f)
    if failures:
        print('%d problem(s) in the BlankShader modules' % len(failures))
        return 1
    print('OK: both BlankShader modules are structurally sound SPIR-V '
          '(one entry point each, model Fragment, ids inside the bound and defined before use)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
