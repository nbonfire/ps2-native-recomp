#!/usr/bin/env python3
"""Regression: eerecomp names the generated code from the ELF symtab, and symbol evidence only ever adds.

What the REA inventory of SLUS_201.40 (HitzFactory 2002, a statically linked, not-stripped MIPS ELF) found:
16969 symbols — 7724 STT_FUNC (every one with a size), 5656 STT_OBJECT, 51 STT_TYPE — in the Sony/SN mangled
grammar (`CopyLetter__11tJerseyBaseP9tFontInfoP11AresTextureP8tUVTableii`, `AnimatorRenderStart__Fv`,
`_$_10cFEEffects`), no Itanium `_Z` names, and every function symbol inside the one RWX PT_LOAD. `.rodata`
holds length-prefixed exception typeinfo names (`13bad_exception`, `9exception`, `10bad_typeid`, `8bad_cast`)
that nothing in the image references — no vtable or typeinfo structure points at them — so the symtab is the
name and location source to consume.

What the translator does with it: every named entry carries its name as a comment above its label, a unit's
file and function carry its lowest named entry's name (sanitized to identifier characters, the unit number
keeping names apart), and an STT_FUNC symbol inside a non-executable PT_LOAD makes that code an entry (the EE
has no NX bit; cf. the static constructors of issue #142). All inputs here are made up; no game data is used.

Checks:
  1. a named ELF: unit files and unit functions carry the suffix, every named entry has its `// <raw name>`
     comment, the first name at an address wins, and the output compiles;
  2. purely additive: the same code without a symtab gives bare `unit_XXXX.cpp` and no comments, and dropping
     the comment lines and the suffixes from the named output reproduces that output byte for byte — labels,
     ids, tables and code are unchanged;
  3. a symtab without function symbols changes nothing: the output is byte for byte the no-symtab one;
  4. the analysis addition: an STT_FUNC symbol in an RW PT_LOAD makes its code an entry — the label is there
     with the symbol and absent without it.
"""
from pathlib import Path
import argparse
import re
import shutil
import struct
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument('--recompiler', type=Path, default=root / 'build/tools/eerecomp')
args = parser.parse_args()
compiler = shutil.which('clang++')   # clang only, like scripts/cxx.sh: the runtime headers use clang builtins that GCC lacks

BASE = 0x100000
RW = 0x200000
NOP = 0
JR_RA = 0x03E00008
def addiu(reg): return 0x24000001 | reg << 21 | reg << 16
def jal(to): return 0x0C000000 | ((to >> 2) & 0x3FFFFFF)

A_NAME = 'CopyLetter__11tJerseyBaseP9tFontInfoP11AresTextureP8tUVTableii'
B_NAME = 'AnimatorRenderStart__Fv'
D_NAME = '9BadName__Fv'
E_NAME = '_$_10cFEEffects'
ALIAS = 'CopyLetter__alias'
C_NAME = 'StaticInit__Fv'

# A -> B -> D -> E, each a call so that even the ELF without a symtab finds every function: the named and the
# unnamed runs must reach exactly the same entries, and only the names may differ.
def program_words():
    words = [0] * 4102
    words[0], words[1], words[2] = addiu(9), jal(BASE + 0x40), NOP                     # A at 0x100000 calls B
    words[16], words[17], words[18] = addiu(10), jal(BASE + 0x4000), NOP               # B at 0x100040 calls D
    words[4096], words[4097], words[4098] = addiu(11), jal(BASE + 0x400C), NOP         # D at 0x104000 calls E
    words[4099], words[4100], words[4101] = addiu(12), JR_RA, NOP                      # E at 0x10400C returns
    return words

def elf(syms=(), segs=None, entry=BASE, words=None):
    """A little endian ELF32 the way eerecomp reads one: a PT_LOAD per segment (one RX holding `words` by
    default), a .text section header, and — when `syms` is given — the .symtab/.strtab section pair behind it.
    `syms`: (value, size, name, info) with info = (bind << 4) | type, type 2 a function and 1 an object."""
    if segs is None:
        segs = [(BASE, 5, b''.join(struct.pack('<I', w) for w in words))]
    ph_off, shstr_ndx = 52, 2
    body = (ph_off + 32 * len(segs) + 3) & ~3
    seg_offs, cur = [], body
    for _, _, data in segs:
        seg_offs.append(cur)
        cur = (cur + len(data) + 3) & ~3
    shstr = b'\0.text\0.shstrtab\0.strtab\0.symtab\0'
    strtab, str_offs = bytearray(b'\0'), []
    for _, _, name, _ in syms:
        str_offs.append(len(strtab))
        strtab += name.encode() + b'\0'
    symtab = bytearray(16)   # the null symbol every symtab starts with
    for (value, size, _name, info), off in zip(syms, str_offs):
        symtab += struct.pack('<IIIBBH', off, value, size, info, 0, 1)
    secs_offs = {}
    for tag, blob in (('.shstrtab', shstr), ('.strtab', bytes(strtab)), ('.symtab', bytes(symtab))):
        secs_offs[tag] = cur
        cur = (cur + len(blob) + 3) & ~3
    secs = [
        (0, 0, 0, 0, 0, 0, 0),                                              # null
        (1, 1, segs[0][0], seg_offs[0], len(segs[0][2]), 0, 0),             # .text, type 1 is what elf.cpp looks for
        (7, 3, 0, secs_offs['.shstrtab'], len(shstr), 0, 0),
        (18, 3, 0, secs_offs['.strtab'], len(strtab), 0, 0),
    ]
    if syms:
        secs.append((27, 2, 0, secs_offs['.symtab'], len(symtab), 3, 16))   # .symtab, its link is .strtab
    sh_off = cur
    data = bytearray(sh_off + 40 * len(secs))
    data[0:6] = b'\x7fELF\x01\x01'
    struct.pack_into('<HHIIIIIHHHHHH', data, 16, 2, 8, 1, entry, ph_off, sh_off, 0, 52, 32, len(segs), 40, len(secs), shstr_ndx)
    for i, (vaddr, flags, segdata) in enumerate(segs):
        struct.pack_into('<IIIIIIII', data, ph_off + 32 * i, 1, seg_offs[i], vaddr, vaddr, len(segdata), len(segdata), flags, 4)
        data[seg_offs[i]:seg_offs[i] + len(segdata)] = segdata
    data[secs_offs['.shstrtab']:secs_offs['.shstrtab'] + len(shstr)] = shstr
    data[secs_offs['.strtab']:secs_offs['.strtab'] + len(strtab)] = strtab
    if syms:
        data[secs_offs['.symtab']:secs_offs['.symtab'] + len(symtab)] = symtab
    for i, (name_off, typ, addr, off, size, link, entsize) in enumerate(secs):
        struct.pack_into('<IIIIIIIIII', data, sh_off + 40 * i, name_off, typ, 0, addr, off, size, link, 0, 0, entsize)
    return bytes(data)

def run(elf_bytes, out):
    (out.parent / 'in.elf').write_bytes(elf_bytes)
    result = subprocess.run([str(args.recompiler.resolve()), str(out.parent / 'in.elf'), '--out', str(out)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return out

def broken_labels(out):
    """The goto targets of the generated units that the file has no label for (as tests/codegen_labels.py)."""
    missing = []
    for unit in sorted(Path(out).glob('*unit*.cpp')):
        text = unit.read_text()
        labels = set(re.findall(r'^(L_[0-9A-F]+):', text, re.M))
        for target in sorted(set(re.findall(r'goto (L_[0-9A-F]+);', text)) - labels):
            missing.append(f'{unit.name}: goto {target}')
    return missing

def compile_check(out):
    if not compiler:
        return []
    units = sorted(Path(out).glob('*.cpp'))
    result = subprocess.run([compiler, '-std=c++20', '-fsyntax-only', '-I' + str(root / 'runtime/include'), '-I' + str(out), *map(str, units)],
                            capture_output=True, text=True)
    return [line for line in result.stderr.splitlines() if 'error' in line] if result.returncode else []

problems = []
with tempfile.TemporaryDirectory(prefix='ps2-rtti-names-') as temp:
    work = Path(temp)

    # 1. the named ELF: suffixes on the units, a comment above every named entry
    syms = [
        (BASE, 12, A_NAME, 0x12),          # a global function
        (BASE, 12, ALIAS, 0x02),           # a local alias at the same address: the first name wins
        (BASE + 0x40, 12, B_NAME, 0x12),
        (BASE + 0x4000, 12, D_NAME, 0x02), # a name that is not an identifier as it stands: it starts with a digit
        (BASE + 0x400C, 12, E_NAME, 0x12),
    ]
    named = run(elf(syms=syms, words=program_words()), work / 'named')
    u0, u1 = named / f'unit_0000_{A_NAME}.cpp', named / 'unit_0001__9BadName__Fv.cpp'
    if not u0.exists() or not u1.exists():
        problems.append(f'the units did not take their names: {sorted(p.name for p in named.iterdir())}')
    else:
        t0, t1 = u0.read_text(), u1.read_text()
        for text, want in ((t0, (A_NAME, B_NAME)), (t1, (D_NAME, E_NAME))):
            for name in want:
                if f'// {name}\n' not in text:
                    problems.append(f'missing the comment for {name}')
        if f'void unit_0000_{A_NAME}(' not in t0 or f'void unit_0001__9BadName__Fv(' not in t1:
            problems.append('the unit functions did not take their names')
        if (named / 'unit_0000.cpp').exists():
            problems.append('the bare unit file is still there next to the named one')
        everything = ''.join(p.read_text() for p in named.iterdir())
        if ALIAS in everything:
            problems.append('the alias name was used although the first name at the address wins')
        hpp, tbl = (named / 'units.hpp').read_text(), (named / 'table.cpp').read_text()
        if f'unit_0000_{A_NAME}' not in hpp or f'unit_0000_{A_NAME}' not in tbl or 'unit_0001__9BadName__Fv' not in tbl:
            problems.append('units.hpp or table.cpp does not carry the unit names')
        problems += [f'named: clang++: {e}' for e in compile_check(named)]
        problems += [f'named: {m}' for m in broken_labels(named)]

    # 2. the same code without a symtab: bare names, and the named output is that output plus names and comments
    bare = run(elf(words=program_words()), work / 'bare')
    bt0, bt1 = (bare / 'unit_0000.cpp').read_text(), (bare / 'unit_0001.cpp').read_text()
    for text, want in ((bt0, (A_NAME, B_NAME)), (bt1, (D_NAME, E_NAME))):
        for name in want:
            if name in text:
                problems.append(f'the symbol-less output carries the name {name}')
    def strip(text):
        for name in (A_NAME, B_NAME, D_NAME, E_NAME):
            text = text.replace(f'// {name}\n', '')
        return text.replace(f'unit_0000_{A_NAME}', 'unit_0000').replace('unit_0001__9BadName__Fv', 'unit_0001')
    expect = {f'unit_0000_{A_NAME}.cpp': 'unit_0000.cpp', 'unit_0001__9BadName__Fv.cpp': 'unit_0001.cpp',
              'units.hpp': 'units.hpp', 'table.cpp': 'table.cpp'}
    if sorted(p.name for p in named.iterdir()) != sorted(expect):
        problems.append(f'the named run wrote {sorted(p.name for p in named.iterdir())}, expected {sorted(expect)}')
    elif sorted(p.name for p in bare.iterdir()) != sorted(expect.values()):
        problems.append(f'the symbol-less run wrote {sorted(p.name for p in bare.iterdir())}')
    else:
        for nf, bf in expect.items():
            if strip((named / nf).read_text()) != (bare / bf).read_text():
                problems.append(f'{nf} differs from {bf} beyond the names and comments')

    # 3. a symtab without function symbols: nothing at all changes
    objs = run(elf(syms=[(BASE + 0x80, 4, 'someGlobal', 0x11)], words=program_words()), work / 'objects')
    if sorted(p.name for p in objs.iterdir()) != sorted(p.name for p in bare.iterdir()):
        problems.append('a symtab of objects only changed which files were written')
    else:
        for p in sorted(bare.iterdir()):
            if (objs / p.name).read_bytes() != p.read_bytes():
                problems.append(f'{p.name} differs although no function symbol exists')

    # 4. a function symbol in an RW segment is code: the entry is there with the symbol, absent without it
    segs = [(BASE, 5, struct.pack('<2I', JR_RA, NOP)), (RW, 6, struct.pack('<3I', addiu(9), JR_RA, NOP))]
    with_sym = run(elf(syms=[(RW, 12, C_NAME, 0x12)], segs=segs), work / 'rw-sym')
    without = run(elf(segs=segs), work / 'rw-none')
    u40 = with_sym / 'unit_0040_StaticInit__Fv.cpp'
    if not u40.exists():
        problems.append(f'the RW-segment function did not become an entry: {sorted(p.name for p in with_sym.iterdir())}')
    else:
        t = u40.read_text()
        if '// StaticInit__Fv\n' not in t or 'L_00200000:' not in t:
            problems.append('the RW-segment entry lacks its name or its label')
        if not (with_sym / 'unit_0000.cpp').exists():
            problems.append('the unnamed X-segment function lost its plain unit name')
        problems += [f'rw: clang++: {e}' for e in compile_check(with_sym)]
    if any('L_00200000' in p.read_text() for p in without.glob('*.cpp')):
        problems.append('the RW-segment code became an entry although no symbol names it')

if problems:
    raise SystemExit('symbol names regressed:\n  ' + '\n  '.join(problems[:8]))
print('RTTI/symtab naming passed')