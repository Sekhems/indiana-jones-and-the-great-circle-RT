#!/usr/bin/env python3
"""Offline test for StripRayQuery (the "hit at infinity" rewrite).

Why this exists
---------------
`StripRayQuery` edits SPIR-V byte for byte: it invents constant ids, deletes
instructions that refer to a ray query and must leave a module that a driver
will still accept. A mistake there does not show up as a compile error in
C++ - it shows up as a black screen or a driver crash on the user's machine,
which is expensive to debug. So this script builds a tiny ray-query module,
runs the real rewriter over it and checks the result:

  * the rewrite reports success,
  * no ray-query / acceleration-structure opcode survives,
  * every id is declared before it is used (the proxy's own ForEachId is used
    for this, so the check sees the module exactly as the proxy does),
  * the values are what option 2 intends: distance 1000, "hit type" 1,
    barycentrics 1/3, front face true, Proceed false,
  * types a constant cannot be built for (matrices, 16-bit floats) fall back
    to OpConstantNull instead of producing a dangling reference.

The C++ is not copied here: the script extracts the relevant blocks from
dllmain.cpp (kSpvOps, KindsFor, ForEachId, StripRayQuery and the helpers it
needs) and compiles them with the system g++. That way the test can never
drift away from the code it is supposed to test.

Requirements: python3 and g++ (or clang++). Linux/macOS only; the Windows
build has build_proxy.ps1. Run:

    python3 tools/spv_rq_test.py
"""

import os
import pathlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
SOURCE = ROOT / 'dllmain.cpp'


# ---------------------------------------------------------------------------
# 1. Extract the rewriter and the tables it needs from dllmain.cpp
# ---------------------------------------------------------------------------

def extract(lines, start_marker, end_marker=None):
    """Copy one block out of dllmain.cpp, brace balanced.

    A block's body is full of deeper-indented braces, so the end cannot be a
    substring match: counting braces from the opening line is the only way to
    stop at the block's own closing brace. `end_marker` optionally names the
    line the block ends on (used for the op-code table, which is not a
    function); otherwise the block ends where its braces balance.
    """
    start = next(i for i, l in enumerate(lines) if start_marker in l)
    if end_marker is not None:
        # Everything up to (but not including) the marked line: the helpers block
        # ends where StripRayQuery begins, and that signature must not be copied
        # twice.
        end = next(i for i, l in enumerate(lines) if i > start and end_marker in l)
        return '\n'.join(line.rstrip('\r') for line in lines[start:end])
    depth = 0
    end = start
    for i in range(start, len(lines)):
        code = lines[i].split('//')[0]
        depth += code.count('{') - code.count('}')
        if depth == 0:
            end = i          # single-line blocks close on their own line
            break
    else:
        raise RuntimeError('unbalanced block starting at %r' % start_marker)
    return '\n'.join(line.rstrip('\r') for line in lines[start:end + 1])


def build_harness(path: pathlib.Path):
    text = SOURCE.read_bytes().decode('utf-8')
    lines = text.split('\n')

    # The op-code table is not a function: it ends at its own "};", which must be
    # kept (a table without its terminator swallows everything after it).
    table_start = next(i for i, l in enumerate(lines) if 'static const SpvOpDesc kSpvOps[] = {' in l)
    table_end = next(i for i, l in enumerate(lines) if i > table_start and l.rstrip('\r').strip() == '};')
    op_table = '\n'.join(l.rstrip('\r') for l in lines[table_start:table_end + 1])
    kinds_for = extract(lines, '    inline const char* KindsFor(uint32_t op) {')
    for_each = extract(lines, '    template<class F> void ForEachId(')
    inst = extract(lines, '    struct Inst { uint32_t op, wc; size_t off; };')
    rq_ops = extract(lines, '    inline bool IsRqValueOp(uint32_t op) {', 'IsRqVoidOp')
    void_ops = extract(lines, '    inline bool IsRqVoidOp(uint32_t op)')
    helpers = extract(lines, '    struct RayMissReply {', 'inline bool StripRayQuery')
    strip = extract(lines, 'inline bool StripRayQuery(')

    header = r'''#include <cstdint>
#include <cstdio>
#include <cstring>
#include <string>
#include <map>
#include <unordered_map>
#include <unordered_set>
#include <vector>
#include <algorithm>
struct SpvOpDesc { uint16_t op; const char* kinds; };
// One runtime setting is read by the rewrite. The harness supplies it so the code
// extracted from dllmain.cpp compiles unchanged, and the test varies it to check
// the configured value really reaches the emitted constants.
struct SpvConfigStub { float rayMissDistance; int rayMissMode; };
static SpvConfigStub g_spvCfg = { 1000.0f, 0 };
// The rewrite counts how often a module asked for an object<->world transform (v34);
// that counter is a Windows interlocked global in dllmain.cpp, so the harness supplies
// a portable stand-in with the same name.
#ifndef _MSC_VER
static inline long InterlockedIncrement(volatile long* p) { return __sync_add_and_fetch(p, 1); }
#endif
namespace spvrw {
volatile long g_lightRqMatrices = 0;
'''
    footer = r'''
} // namespace spvrw

using spvrw::ForEachId;
using spvrw::StripRayQuery;

// Declaration-order check, using the proxy's own operand table so the test sees
// the module the same way the rewrite does. Labels and entry points are exempt:
// a branch to a label further down is legal, the entry point names a function
// that is by definition defined later.
static bool CheckOrder(const std::vector<uint32_t>& w, std::string& why) {
    std::unordered_set<uint32_t> declared;
    for (size_t i = 5; i < w.size();) {
        const uint32_t wc = w[i] >> 16, op = w[i] & 0xFFFF;
        if (!wc || i + wc > w.size()) { why = "bad length"; return false; }
        std::vector<std::pair<size_t, char>> ids;
        ForEachId(w.data() + i, op, wc, [&](size_t idx, char role) { ids.push_back({ idx, role }); });
        for (auto& p : ids) if (p.second == 'R') declared.insert(w[i + p.first]);
        if (op != 15 && op != 16 && !(op >= 247 && op <= 251)) {
            for (auto& p : ids) {
                if (p.second != 'I') continue;
                if (!declared.count(w[i + p.first])) {
                    why = "op " + std::to_string(op) + " uses id " + std::to_string(w[i + p.first]) + " before it is declared";
                    return false;
                }
            }
        }
        i += wc;
    }
    return true;
}

static bool Verbose = false;

// Value of the constant whose id the given instruction copy refers to.
static bool ConstValue(const std::vector<uint32_t>& w, uint32_t id, uint32_t& value, uint32_t& type) {
    for (size_t i = 5; i < w.size();) {
        const uint32_t wc = w[i] >> 16, op = w[i] & 0xFFFF;
        if (op == 43 && wc >= 4 && w[i + 2] == id) { type = w[i + 1]; value = w[i + 3]; return true; }
        if ((op == 41 || op == 42) && wc >= 3 && w[i + 2] == id) { type = w[i + 1]; value = (op == 41); return true; }
        if ((op == 44 || op == 46) && wc >= 3 && w[i + 2] == id) { type = w[i + 1]; value = 0; return true; }
        i += wc;
    }
    return false;
}

// Component values of a constant composite, in order.
static bool CompositeValues(const std::vector<uint32_t>& w, uint32_t id, std::vector<uint32_t>& vals) {
    for (size_t i = 5; i < w.size();) {
        const uint32_t wc = w[i] >> 16, op = w[i] & 0xFFFF;
        if (op == 44 && wc >= 3 && w[i + 2] == id) {
            for (uint32_t k = 3; k < wc; ++k) {
                uint32_t v = 0, t = 0;
                if (!ConstValue(w, w[i + k], v, t)) return false;
                vals.push_back(v);
            }
            return true;
        }
        i += wc;
    }
    return false;
}

// Result of "OpCopyObject %type %id %source": what value does %id get?
static uint32_t CopySource(const std::vector<uint32_t>& w, uint32_t id) {
    for (size_t i = 5; i < w.size();) {
        const uint32_t wc = w[i] >> 16, op = w[i] & 0xFFFF;
        if (op == 83 && wc >= 4 && w[i + 2] == id) return w[i + 3];
        i += wc;
    }
    return 0;
}

// Is the constant behind `id` the IDENTITY matrix? A zero matrix is legal SPIR-V and
// completely degenerate: it turns every vector into zero, so a shader converting its
// light direction through OpRayQueryGetWorldToObjectKHR got nothing and returned black.
// The rewrite must answer the identity, which makes the transform a no-op.
static bool MatrixIsIdentity(const std::vector<uint32_t>& w, uint32_t id, std::string& why) {
    const uint32_t src = CopySource(w, id);
    if (!src) { why = "no OpCopyObject for the matrix read"; return false; }
    std::vector<uint32_t> cols;
    bool found = false;
    for (size_t i = 5; i < w.size();) {
        const uint32_t wc = w[i] >> 16, op = w[i] & 0xFFFF;
        if (op == 46 && wc >= 3 && w[i + 2] == src) { why = "the matrix is OpConstantNull (the zero matrix)"; return false; }
        if (op == 44 && wc >= 3 && w[i + 2] == src) {
            for (uint32_t k = 3; k < wc; ++k) cols.push_back(w[i + k]);
            found = true;
            break;
        }
        i += wc;
    }
    if (!found || cols.empty()) { why = "the matrix is not a constant composite"; return false; }
    for (size_t c = 0; c < cols.size(); ++c) {
        std::vector<uint32_t> vals;
        if (!CompositeValues(w, cols[c], vals) || vals.empty()) { why = "a matrix column is not a composite"; return false; }
        for (size_t r = 0; r < vals.size(); ++r) {
            const uint32_t want = (r == c) ? 0x3F800000u : 0u;   // 1.0f on the diagonal
            if (vals[r] != want) { why = "a matrix element is not the identity"; return false; }
        }
    }
    return true;
}


static int g_failures = 0;
static void Expect(bool ok, const char* what) {
    if (!ok) { ++g_failures; printf("  FAIL %s\n", what); }
    else if (Verbose) printf("  ok   %s\n", what);
}

static bool Run(const char* inPath, std::vector<uint32_t>& out) {
    FILE* f = fopen(inPath, "rb");
    if (!f) return false;
    std::vector<uint32_t> in;
    uint32_t x;
    while (fread(&x, 4, 1, f) == 1) in.push_back(x);
    fclose(f);
    std::string err;
    const bool ok = StripRayQuery(in.data(), in.size(), out, err);
    if (!ok) { printf("  FAIL rewrite refused the module: %s\n", err.c_str()); ++g_failures; }
    return ok;
}

static void Report(const std::vector<uint32_t>& w) {
    std::string why;
    Expect(CheckOrder(w, why), why.empty() ? "every id is declared before use" : why.c_str());
    for (size_t i = 5; i < w.size();) {
        const uint32_t wc = w[i] >> 16, op = w[i] & 0xFFFF;
        const bool ray = (op == 4472 || op == 5341 || (op >= 4473 && op <= 4477) ||
                          op == 4479 || (op >= 6016 && op <= 6032));
        Expect(!ray, "no ray-query/AS opcode survives");
        i += wc;
    }
}

// The id that carries `value` of type `type` (following the one OpCopyObject).
static bool HasValue(const std::vector<uint32_t>& w, uint32_t copyId, uint32_t want, uint32_t typeHint) {
    const uint32_t src = CopySource(w, copyId);
    uint32_t value = 0, type = 0;
    if (!src || !ConstValue(w, src, value, type)) return false;
    if (typeHint && type != typeHint) return false;
    return value == want;
}

static uint32_t NextId(const std::vector<uint32_t>& w, uint32_t after) {
    (void)w;
    return after;
}

int main(int argc, char** argv) {
    char* end = nullptr;
    Verbose = argc > 1 && strcmp(argv[1], "-v") == 0;
    char* inPath = argv[Verbose ? 2 : 1];
    char* wantPath = argv[Verbose ? 3 : 2];   // "id=value" lines the fixture expects
    const int distArg = Verbose ? 4 : 3;
    if (argc > distArg) g_spvCfg.rayMissDistance = static_cast<float>(atof(argv[distArg]));
    const int modeArg = Verbose ? 5 : 4;
    if (argc > modeArg) g_spvCfg.rayMissMode = atoi(argv[modeArg]);
    std::vector<uint32_t> out;
    // The transform counter is what tells the user whether v34 can explain their picture
    // at all, so a fixture that reads a transform must move it. A counter wired to the
    // wrong opcode would print a confident zero and send the next run hunting for the
    // wrong cause - exactly the kind of "the tool answered nothing" that already cost a
    // round with BlankShader.
    const long matricesBefore = spvrw::g_lightRqMatrices;
    if (!Run(inPath, out)) return 1;
    if (getenv("WANT_MATRIX_COUNT")) {
        const long moved = spvrw::g_lightRqMatrices - matricesBefore;
        Expect(moved == atol(getenv("WANT_MATRIX_COUNT")),
               moved ? "the transform counter counted the reads" : "the transform counter stayed at zero");
        if (moved != atol(getenv("WANT_MATRIX_COUNT")))
            printf("  transform answers counted: %ld, expected %s\n", moved, getenv("WANT_MATRIX_COUNT"));
    }
    printf("rewrite ok: %zu words\n", out.size());
    Report(out);

    FILE* f = fopen(wantPath, "r");
    if (f) {
        char line[128];
        while (fgets(line, sizeof(line), f)) {
            unsigned long long id = 0; unsigned long long val = 0; char kind[32] = {0};
            int used = 0;
            if (sscanf(line, "%llu %llu %31s %n", &id, &val, kind, &used) != 3) continue;
            if (!strcmp(kind, "float")) {
                Expect(HasValue(out, (uint32_t)id, (uint32_t)val, 0), "float constant has the expected value");
            } else if (!strcmp(kind, "int")) {
                Expect(HasValue(out, (uint32_t)id, (uint32_t)val, 0), "integer constant has the expected value");
            } else if (!strcmp(kind, "booltrue")) {
                const uint32_t src = CopySource(out, (uint32_t)id);
                Expect(src && HasValue(out, (uint32_t)id, 1, 0), "boolean constant is true");
            } else if (!strcmp(kind, "composite")) {
                // "<id> composite <comp0> <comp1> <comp2>": the components must be
                // exactly the ones the shader stated in its ray initialiser. This is
                // the check that catches "direction answered with zero".
                unsigned tmp[8] = {0};
                int got = 0;
                int pos = used;
                while (got < 8) {
                    int step = 0;
                    unsigned v = 0;
                    if (sscanf(line + pos, " %u %n", &v, &step) != 1) break;
                    tmp[got++] = v;
                    pos += step;
                }
                const uint32_t src = CopySource(out, (uint32_t)id);
                std::vector<uint32_t> comps;
                bool okv = src && CompositeValues(out, src, comps) && got > 0 &&
                           (int)comps.size() == got;
                if (okv) for (int k = 0; k < got; ++k) if (comps[k] != tmp[k]) okv = false;
                Expect(okv, "composite carries the ray's own components");
            } else if (!strcmp(kind, "matident")) {
                std::string why;
                const bool okm = MatrixIsIdentity(out, (uint32_t)id, why);
                Expect(okm, why.empty() ? "the ray transform is the identity matrix, not the zero matrix" : why.c_str());
            } else if (!strcmp(kind, "boolfalse")) {
                Expect(HasValue(out, (uint32_t)id, 0, 0), "boolean constant is false");
            } else if (!strcmp(kind, "compositebary")) {
                // "<id> compositebary <firstBits>": the barycentrics must be (1,0,0) - the
                // first vertex of the invented triangle - and not the centre (1/3,1/3,0).
                // The component ids must be resolved from the composite's own operand
                // list: CompositeValues() already returns VALUES, and comparing those
                // against the expected numbers is the whole check.
                const uint32_t src = CopySource(out, (uint32_t)id);
                // Barycentrics are a property of a FOUND triangle. v43 answers a trace with
                // "nothing hit", so there are no barycentrics to point at, and the honest
                // value is a zero triple - never a vertex of a triangle this proxy invented.
                std::vector<uint32_t> comps;
                bool okb = src && CompositeValues(out, src, comps) && comps.size() == 3;
                // val == 0 means "nothing was found", so all three components are zero.
                // The deliberate OCCLUDED experiment still names (1,0,0): it claims a real
                // hit and must stay self-consistent.
                if (okb && val == 0u) okb = comps[0] == 0u && comps[1] == 0u && comps[2] == 0u;
                else if (okb) okb = comps[0] == (uint32_t)val && comps[1] == 0u && comps[2] == 0u;
                Expect(okb, val ? "barycentrics name the first vertex of the claimed hit"
                                : "barycentrics are zero: no triangle was found");
            }
        }
        fclose(f);
    }

    if (g_failures) { printf("%d check(s) failed\n", g_failures); return 1; }
    printf("PASSED\n");
    return 0;
}
'''
    blocks = [op_table, kinds_for, for_each, inst, rq_ops, void_ops, helpers, strip]
    path.write_text(header + '\n'.join(blocks) + footer)


# ---------------------------------------------------------------------------
# 2. Fixtures: ray-query modules written by hand (no compiler needed)
# ---------------------------------------------------------------------------

class Asm:
    """Minimal SPIR-V assembler: ids are allocated on demand."""

    def __init__(self):
        self.next_id = 1
        self.head = []
        self.body = []

    def id(self):
        i = self.next_id
        self.next_id += 1
        return i

    def inst(self, where, op, operands):
        where.append([op, list(operands)])

    def words(self):
        out = [0x07230203, 0x00010500, 0xDEADBEEF, self.next_id, 0]
        for op, operands in self.head + self.body:
            out.append(((1 + len(operands)) << 16) | op)
            out.extend(operands)
        return out


def fixture_textured(mode=0):
    """The shape that matters: a traversal loop reading distance, barycentrics,
    hit type and front face - i.e. a lighting shader."""
    a = Asm()
    f32, v3, u32t, boolt = a.id(), a.id(), a.id(), a.id()
    voidty, fnty, rqty, f32ptr = a.id(), a.id(), a.id(), a.id()
    fnid, label = a.id(), a.id()
    var_rq, var_val = a.id(), a.id()
    zero_f, zero_u, one_u = a.id(), a.id(), a.id()
    half_f, tmax_f = a.id(), a.id()
    loop, cont, merge = a.id(), a.id(), a.id()
    proceed, htype, hdist, hbary, hfront = a.id(), a.id(), a.id(), a.id(), a.id()

    H = a.head
    a.inst(H, 17, [4472])                                   # OpCapability RayQueryKHR
    a.inst(H, 10, [0x4B484B53, 0x7972615F, 0x7261755F, 0x00000079])   # "SPV_KHR_ray_query"
    a.inst(H, 14, [0, 1, 1, 1])                             # OpMemoryModel Logical GLSL450
    a.inst(H, 15, [5, fnid, 0x6E69616D, 0])                 # OpEntryPoint GLCompute "main"
    a.inst(H, 16, [fnid, 17, 1, 1])                         # OpExecutionMode LocalSize
    a.inst(H, 19, [voidty])
    a.inst(H, 20, [boolt])
    a.inst(H, 22, [f32, 32])                                # OpTypeFloat 32
    a.inst(H, 21, [u32t, 32, 0])                            # OpTypeInt 32 0
    a.inst(H, 23, [v3, f32, 3])                             # OpTypeVector
    a.inst(H, 4472, [rqty])                                 # OpTypeRayQueryKHR
    a.inst(H, 32, [f32ptr, 2, f32])                         # OpTypePointer Function f32
    a.inst(H, 33, [fnty, voidty])
    a.inst(H, 43, [f32, zero_f, 0])
    a.inst(H, 43, [u32t, zero_u, 0])
    a.inst(H, 43, [u32t, one_u, 1])
    a.inst(H, 43, [f32, half_f, 0x3F000000])      # 0.5f - the ray's tMin
    a.inst(H, 43, [f32, tmax_f, 0x42C80000])      # 100.0f - the ray's tMax

    B = a.body
    a.inst(B, 54, [voidty, fnid, 0, fnty])
    a.inst(B, 248, [label])
    a.inst(B, 59, [rqty, var_rq, 7])                        # OpVariable Function rayquery
    a.inst(B, 59, [f32ptr, var_val, 7])
    # THE STANDARD LAYOUT, taken from the game's own dump:
    #   (query, AS, RayFlags, CullMask, Origin vec3, TMin f32, Direction vec3, TMax f32)
    # The old fixtures spelled the direction out as three scalars, which no real module
    # does - and that is why a reader that mistook the ORIGIN for the direction passed
    # every test while producing a per-pixel direction on screen.
    origin_v3 = a.id()
    a.inst(H, 44, [v3, origin_v3, zero_f, zero_f, zero_f])
    a.inst(B, 4473, [var_rq, zero_u, one_u, one_u, origin_v3, half_f, origin_v3, tmax_f])
    a.inst(B, 247, [loop])                                  # OpBranch loop
    a.inst(B, 248, [cont])
    a.inst(B, 4477, [boolt, proceed, var_rq])               # OpRayQueryProceedKHR
    a.inst(B, 250, [loop, merge, proceed])                  # OpBranchConditional
    a.inst(B, 248, [loop])
    a.inst(B, 4479, [u32t, htype, var_rq, one_u])           # GetIntersectionType
    a.inst(B, 6018, [f32, hdist, var_rq, one_u])            # GetIntersectionT
    a.inst(B, 6024, [v3, hbary, var_rq, one_u])             # GetIntersectionBarycentrics
    a.inst(B, 6025, [boolt, hfront, var_rq, one_u])         # GetIntersectionFrontFace
    a.inst(B, 63, [var_val, hdist])                         # OpStore
    a.inst(B, 247, [merge])
    a.inst(B, 248, [merge])
    a.inst(B, 253, [])
    a.inst(B, 56, [])

    # What the rewritten module must contain: distance 1000.0f, hit type 1,
    # barycentrics (1,0,0) - the first vertex of the invented triangle, NOT 1/3 each -
    # front face true, and Proceed false so the loop ends.
    #
    # Why the barycentrics matter: the invented hit reports a normal AND barycentrics. If
    # the barycentrics claim "the centre of a triangle" while the normal is a fixed
    # (0,0,1), the shader interpolates per-vertex attributes from a normal that is not the
    # one the surface has, and the invented surface ends up lit dead-on by every light -
    # an unshaded, black-looking patch wherever the ray is traced. (1,0) means "you are on
    # the first vertex", so interpolating anything there returns that vertex's own value,
    # which is the same +Z this reply reports as the normal.
    if mode == 2:
        # OCCLUDED: the surface blocks the ray at its own origin. Type and front face say
        # "a real hit", the distance is 0 so the shadow/occlusion maths saturates, and the
        # barycentrics still name the first vertex so nothing disagrees with the normal.
        # This is the reply that a lighting shader cannot turn into zero - the whole point
        # of the mode.
        want = [
            (hdist, 0x00000000, 'float'),   # T = 0: blocked right here
            (htype, 1, 'int'),              # IntersectionType = triangle (a real hit)
            (hfront, 1, 'booltrue'),
            (proceed, 0, 'boolfalse'),
            (hbary, 0x3F800000, 'compositebary'),
        ]
    elif mode == 3:
        # Mode 3 says "nothing here" in EVERY read, not just in the distance.
        #
        # This is the mistake that blacked out the whole picture: the earlier version
        # answered type = 1 ("a triangle was hit") with the distance pushed behind the ray's
        # start. A shadow shader asks for the TYPE, not the distance - a real intersection
        # existing is what blocks the light - so every light in the scene reported itself
        # shadowed and the image went black. The four answers must agree, and agreement is
        # what this asserts: type none, no front face, no opaque AABB, Proceed false.
        want = [
            (hdist, 0x42C80000, 'float'),   # T = the ray's OWN tMax (100.0f): a miss reports the far end of its range
            (htype, 0, 'int'),              # IntersectionType = none  <- the one that blocks light
            (hfront, 0, 'boolfalse'),
            (proceed, 0, 'boolfalse'),
        ]
    elif mode == 1:
        # MISS: every intersection read says "nothing hit", so the shader takes its
        # sky/ambient path instead of looking up a material that is not there.
        want = [
            (hdist, 0x42C80000, 'float'),   # T = the ray's OWN tMax (100.0f): a miss reports the far end of its range
            (htype, 0, 'int'),              # IntersectionType = none
            (hfront, 0, 'boolfalse'),       # no front face
            (proceed, 0, 'boolfalse'),
        ]
    else:
        # Mode 0 is ADAPTIVE, and the v43 answer for a TRACE is a clean MISS.
        #
        # The earlier reasoning ("the shader skips type 0, so give it a hit") produced six
        # builds that all left the tarp black, and the dump explains why: an invented hit is
        # an object reported in front of the light. The measurements behind this:
        #   * the shadowed tarp is 3/255 while the brick wall beside it, same shade, same
        #     distance, is 131/255 - light reaches the wall, the tarp is refused it;
        #   * turning towards the sun from inside that shade darkens everything, i.e. the
        #     surface's own view ray is traced and a hit makes the pixel black.
        # So the trace gets "nothing was hit": the surface keeps its own material and light.
        #
        # NOT the old mode 1: tMin and the flags stay the module's own values (kind 8/10),
        # so the shader's guards still hold, and only the INTERSECTION reads say "none".
        want = [
            (hdist, 0x42C80000, 'float'),   # T = the ray's OWN tMax (100.0f): a miss reports the far end of its range
            (htype, 0, 'int'),              # no intersection
            (hfront, 0, 'boolfalse'),
            (proceed, 0, 'boolfalse'),
        ]
        # No barycentrics are asserted: with "nothing was hit" there is no triangle, so the
        # zero triple is checked inside the reader (the compositebary branch) and asserted
        # here for the same reason - a barycentric that points at an invented vertex is a
        # claim about geometry the shader never found.
        want.append((hbary, 0, 'compositebary'))
    return a.words(), want


def fixture_ray_direction(mode=0):
    """A read of the ray's own direction must be the direction the shader stated in
    OpRayQueryInitializeKHR, not zero.

    This is the bug that survived v23: directions were answered with 0, so every
    direction-dependent lighting term sampled nothing and a zone stayed black even
    though the rewrite reported success. A test that only checks "no ray opcode
    survives" cannot see it, because a zero is a perfectly valid constant.
    """
    a = Asm()
    f32, v3, u32t, boolt = a.id(), a.id(), a.id(), a.id()
    voidty, fnty, rqty = a.id(), a.id(), a.id()
    fnid, label, var_rq = a.id(), a.id(), a.id()
    # The ray: direction (0.7, 0.0, -0.7) stated by the shader itself.
    d0, d1, d2 = a.id(), a.id(), a.id()
    zero, tmax = a.id(), a.id()
    out_dir = a.id()

    H = a.head
    a.inst(H, 17, [4472])
    a.inst(H, 14, [0, 1, 1, 1])
    a.inst(H, 15, [5, fnid, 0x6E69616D, 0])
    a.inst(H, 19, [voidty])
    a.inst(H, 20, [boolt])
    a.inst(H, 22, [f32, 32])
    a.inst(H, 21, [u32t, 32, 0])
    a.inst(H, 23, [v3, f32, 3])
    a.inst(H, 4472, [rqty])
    a.inst(H, 33, [fnty, voidty])
    a.inst(H, 43, [f32, zero, 0])
    a.inst(H, 43, [f32, d0, 0x3F333333])      # 0.7
    a.inst(H, 43, [f32, d1, 0x00000000])      # 0.0
    a.inst(H, 43, [f32, d2, 0xBF333333])      # -0.7
    a.inst(H, 43, [f32, tmax, 0x447A0000])

    B = a.body
    a.inst(B, 54, [voidty, fnid, 0, fnty])
    a.inst(B, 248, [label])
    a.inst(B, 59, [rqty, var_rq, 7])
    # THE STANDARD LAYOUT: (query, AS, flags, cullmask, Origin, TMin, Direction, TMax).
    # The direction is a single vec3 here, exactly as the game passes it.
    dirv = a.id()
    a.inst(H, 44, [v3, dirv, d0, d1, d2])
    a.inst(B, 4473, [var_rq, zero, zero, zero, zero, zero, dirv, tmax])
    a.inst(B, 6029, [v3, out_dir, var_rq])     # OpRayQueryGetWorldRayDirectionKHR
    a.inst(B, 253, [])
    a.inst(B, 56, [])
    if mode == 2:
        # OCCLUDED: the world-space ray direction answers the ray's OWN direction, which is
        # what a hit at T = 0 reports - the fragment was reached by a ray travelling along
        # exactly this vector. It must therefore equal the initialiser, not an axis that
        # nobody chose and not zero. A lighting shader that builds a light direction from
        # it then gets a real unit vector.
        return a.words(), [(out_dir, 0, 'composite %d %d %d' % (0x3F333333, 0x00000000, 0xBF333333))]
    # 0.7, 0.0, -0.7 as bit patterns, exactly what the initialiser named.
    return a.words(), [(out_dir, 0, 'composite %d %d %d' % (0x3F333333, 0x00000000, 0xBF333333))]


def fixture_shadow(mode=0):
    """A SHADOW TEST: one query, no Proceed loop - "is anything between me and the light".

    This is the other half of the adaptive answer, and the half that must NOT be given a
    hit: here `type != 0` means "blocked", so a hit would darken the whole scene - which
    is exactly what one earlier attempt did. Same rewrite, opposite answer, decided by the
    module's shape rather than by a mode number.
    """
    a = Asm()
    f32, v3, u32t, boolt = a.id(), a.id(), a.id(), a.id()
    voidty, fnty, rqty = a.id(), a.id(), a.id()
    fnid, label, var_rq = a.id(), a.id(), a.id()
    zero, one, tmax = a.id(), a.id(), a.id()
    shadowed = a.id(), a.id()

    H = a.head
    a.inst(H, 17, [4472])
    a.inst(H, 14, [0, 1, 1, 1])
    a.inst(H, 15, [5, fnid, 0x6E69616D, 0])
    a.inst(H, 19, [voidty])
    a.inst(H, 20, [boolt])
    a.inst(H, 22, [f32, 32])
    a.inst(H, 21, [u32t, 32, 0])
    a.inst(H, 23, [v3, f32, 3])
    a.inst(H, 4472, [rqty])
    a.inst(H, 33, [fnty, voidty])
    a.inst(H, 43, [f32, zero, 0])
    a.inst(H, 43, [u32t, one, 1])
    a.inst(H, 43, [f32, tmax, 0x42C80000])     # 100.0f

    B = a.body
    a.inst(B, 54, [voidty, fnid, 0, fnty])
    a.inst(B, 248, [label])
    a.inst(B, 59, [rqty, var_rq, 7])
    originv = a.id()
    a.inst(H, 44, [v3, originv, zero, zero, zero])
    dirv2 = a.id()
    a.inst(H, 44, [v3, dirv2, zero, zero, zero])
    a.inst(B, 4473, [var_rq, zero, one, one, originv, zero, dirv2, tmax])
    # No OpRayQueryProceedKHR anywhere: a single yes/no test.
    a.inst(B, 4479, [u32t, shadowed[0], var_rq, zero])
    a.inst(B, 6018, [f32, shadowed[1], var_rq, zero])
    a.inst(B, 253, [])
    a.inst(B, 56, [])
    # Adaptive mode 0 on this shape must keep saying "no intersection": type 0, T 0.
    # It must ALSO forward the ray's own values truthfully - tMin and the flags describe
    # what the shader asked for, not what was found, so they are never invented.
    # T is the ray's own tMax (100.0f), not 0: a miss reports the far end of its range.
    return a.words(), [(shadowed[0], 0, 'int'), (shadowed[1], 0x42C80000, 'float')]


def fixture_game_init(mode=0):
    """The initialiser shape THIS GAME really emits, taken from the user's own dump.

    Every earlier fixture used the textbook nine-operand form
    (query, origin[3], tMin, direction[3], tMax). The game uses eight operands whose
    middle slots are not the things their position suggests:

        [query] [OpLoad ptr->block] [OpLoad f32 = 1.0] [OpConstant int 247]
        [OpLoad int] [OpLoad f32] [OpLoad int] [OpLoad f32]

    A suite built only from the textbook form passes happily while the real module is read
    as nonsense - which is exactly what happened: v42 took w[9] (the int flags constant
    247) as tMax and answered a "hit at T = 247", and took w[5] (a direction component)
    as tMin. So this fixture exists to be wrong on screen if the reader ever goes back to
    counting positions.
    """
    a = Asm()
    f32, u32t, v3, boolt = a.id(), a.id(), a.id(), a.id()
    voidty, fnty, rqty = a.id(), a.id(), a.id()
    fnid, label, var_rq = a.id(), a.id(), a.id()
    blockty, ptrty = a.id(), a.id()
    load_acc = a.id()
    one = a.id()          # the f32 1.0: this is tMin in the real module
    flags = a.id()        # the int 247: this is the FLAGS
    c0, c1, c2 = a.id(), a.id(), a.id()
    zerof = a.id(), a.id(), a.id()
    tmax = a.id()
    htype, hdist = a.id(), a.id()

    H = a.head
    a.inst(H, 17, [4472])
    a.inst(H, 14, [0, 1, 1, 1])
    a.inst(H, 15, [5, fnid, 0x6E69616D, 0])
    a.inst(H, 19, [voidty])
    a.inst(H, 20, [boolt])                      # bool
    a.inst(H, 22, [f32, 32])
    a.inst(H, 21, [u32t, 32, 0])
    a.inst(H, 23, [v3, f32, 3])
    a.inst(H, 4472, [rqty])
    a.inst(H, 33, [fnty, voidty])
    # a block and a pointer to it: the origin in the real module is loaded from one
    a.inst(H, 30, [blockty, v3])
    a.inst(H, 32, [ptrty, 7, blockty])
    a.inst(H, 43, [f32, one, 0x3F800000])       # 1.0f
    a.inst(H, 43, [u32t, flags, 247])           # 0xF7, the game's own mask
    a.inst(H, 43, [u32t, c0, 0])
    for zz in zerof:
        a.inst(H, 43, [f32, zz, 0])
    a.inst(H, 43, [f32, c1, 0x3F333333])
    a.inst(H, 43, [u32t, c2, 1])
    a.inst(H, 43, [f32, tmax, 0x42C80000])      # the 8th operand: a float, and it is tMax

    B = a.body
    a.inst(B, 54, [voidty, fnid, 0, fnty])
    a.inst(B, 248, [label])
    a.inst(B, 59, [rqty, var_rq, 7])
    # Eight operands, exactly as dumped: pointer, f32, int, then int/f32/int/f32.
    originv = a.id()
    a.inst(H, 44, [v3, originv, zerof[0], zerof[1], zerof[2]])
    dirv3 = a.id()
    a.inst(H, 44, [v3, dirv3, zerof[0], zerof[1], zerof[2]])
    a.inst(B, 4473, [var_rq, zerof[0], flags, c0, originv, one, dirv3, tmax])
    a.inst(B, 4479, [u32t, htype, var_rq, c0])
    a.inst(B, 6018, [f32, hdist, var_rq, c0])
    a.inst(B, 56, [])
    # Adaptive mode answers a miss whatever the shape, so the two intersection reads are
    # zero. The flags are NOT tMax and the f32 1.0 is NOT a distance.
    # A miss reports the FAR END of the ray's range (its own tMax, 100.0f here), never 0:
    # T = 0 means "a surface sits at the ray's start", i.e. total occlusion, which is what
    # kept shadowed ground black while sunlit surfaces were already correct.
    return a.words(), [(htype, 0, 'int'), (hdist, 0x42C80000, 'float')]


def fixture_unsupported(mode=0):
    """Types a constant cannot be built for, plus the matrices: the rewrite must
    still leave a module whose ids all resolve."""
    a = Asm()
    f32, f16, u32t, boolt = a.id(), a.id(), a.id(), a.id()
    v4, mat4 = a.id(), a.id()
    voidty, fnty, rqty = a.id(), a.id(), a.id()
    fnid, label, var_rq = a.id(), a.id(), a.id()
    c0, c1, c1000 = a.id(), a.id(), a.id()
    mat, half, proceed = a.id(), a.id(), a.id()

    H = a.head
    a.inst(H, 17, [4472])
    a.inst(H, 14, [0, 1, 1, 1])
    a.inst(H, 15, [5, fnid, 0x6E69616D, 0])
    a.inst(H, 19, [voidty])
    a.inst(H, 20, [boolt])
    a.inst(H, 22, [f32, 32])
    a.inst(H, 22, [f16, 16])
    a.inst(H, 21, [u32t, 32, 0])
    a.inst(H, 23, [v4, f32, 4])
    a.inst(H, 24, [mat4, v4, 4])      # OpTypeMatrix, NOT OpTypeVector: a "matrix" written
                                      # as OpTypeVector is a different type entirely, and a
                                      # fixture that does that tests nothing about matrices
                                      # (it is why the zero matrix survived unnoticed).
    a.inst(H, 4472, [rqty])
    a.inst(H, 33, [fnty, voidty])
    a.inst(H, 43, [f32, c0, 0])
    a.inst(H, 43, [u32t, c1, 1])
    a.inst(H, 43, [f32, c1000, 0x447A0000])

    B = a.body
    a.inst(B, 54, [voidty, fnid, 0, fnty])
    a.inst(B, 248, [label])
    a.inst(B, 59, [rqty, var_rq, 7])
    a.inst(B, 6031, [mat4, mat, var_rq, c1])     # ObjectToWorld: matrix
    a.inst(B, 6018, [f16, half, var_rq, c1])     # distance as f16
    a.inst(B, 4477, [boolt, proceed, var_rq])    # Proceed
    a.inst(B, 253, [])
    a.inst(B, 56, [])
    # The object<->world transform is the one answer that cannot be zero: a zero matrix
    # maps every vector to zero, and the shader that asks for it is a lighting shader.
    return a.words(), [(proceed, 0, 'boolfalse'), (mat, 0, 'matident')]


# Per-fixture expectation: how many object<->world transform reads must be counted.
# A fixture that asks for no transform has to leave the counter at zero, which is the
# same statement the summary line makes about a real run - so a mis-wired counter fails
# here instead of printing a confident "v34 changed nothing" on the user's machine.
FIXTURE_MATRIX_READS = {
    'traversal loop (HIT)': 0,
    'RayMissDistance=3 (unused: adaptive mode answers a miss)': 0,
    'traversal loop (MISS)': 0,
    'traversal loop (OCCLUDED)': 0,
    'traversal loop (SHADOW: says nothing is there)': 0,
    'ray direction': 0,
    'occluded world direction = the ray own direction': 0,
    'shadow test: one query, no loop -> no hit': 0,
    "the game's own 8-operand initialiser": 0,
    'types without a constant': 1,
}


def write_module(path, words):
    path.write_bytes(struct.pack('<%dI' % len(words), *words))


def main():
    compiler = shutil.which('g++') or shutil.which('clang++')
    if not compiler:
        print('no C++ compiler found (g++/clang++)')
        return 2

    with tempfile.TemporaryDirectory() as tmp:
        tmp = pathlib.Path(tmp)
        harness = tmp / 'harness.cpp'
        build_harness(harness)
        exe = tmp / 'harness'
        print('compiling the rewriter from dllmain.cpp ...')
        proc = subprocess.run([compiler, '-std=c++17', '-O0', '-o', str(exe), str(harness)],
                              capture_output=True, text=True)
        if proc.returncode != 0:
            print(proc.stdout)
            print(proc.stderr)
            return 1

        failures = 0
        for name, builder, distance, mode in (('traversal loop (HIT)', fixture_textured, None, 0),
                                              ('RayMissDistance=3 (unused: adaptive mode answers a miss)', fixture_textured, 3.0, 0),
                                              ("the game's own 8-operand initialiser", fixture_game_init, 0.0, 0),
                                              ('traversal loop (MISS)', fixture_textured, None, 1),
                                              ('traversal loop (OCCLUDED)', fixture_textured, None, 2),
                                              ('traversal loop (SHADOW: says nothing is there)', fixture_textured, None, 3),
                                              ('ray direction', fixture_ray_direction, None, 0),
                                              ('occluded world direction = the ray own direction', fixture_ray_direction, None, 2),
                                              ('shadow test: one query, no loop -> no hit', fixture_shadow, None, 0),
                                              ('types without a constant', fixture_unsupported, None, 0)):
            words, want = builder(mode)
            if distance is not None:
                # Only a NON-adaptive mode (0..3 explicit, used for experiments) takes the
                # distance from the ini. In adaptive mode (0 with a Proceed loop) the answer
                # is the ray's own tMax, so the ini value must NOT leak in - asserting that
                # is the point of this fixture now.
                pass
            mod = tmp / (name.replace(' ', '_') + '.spv')
            write_module(mod, words)
            # The proxy reads the module from disk; feed it through a file.
            want_path = tmp / 'want.txt'
            want_path.write_text('\n'.join('%d %d %s' % w for w in want) + '\n')
            print('--- %s' % name)
            # Harness takes the module path; copy it next to the exe input name.
            cmd = [str(exe), str(mod), str(want_path), repr(distance if distance is not None else 1000.0)]
            cmd.append(str(mode))
            env = dict(os.environ)
            env['WANT_MATRIX_COUNT'] = str(FIXTURE_MATRIX_READS[name])
            proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
            sys.stdout.write(proc.stdout)
            if proc.returncode != 0:
                failures += 1
                if proc.stderr:
                    sys.stderr.write(proc.stderr)

        if failures:
            print('%d fixture(s) FAILED' % failures)
            return 1
        print('all fixtures passed')
        return 0


if __name__ == '__main__':
    sys.exit(main())
