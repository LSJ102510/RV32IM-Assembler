#!/usr/bin/env python3
"""RV32IM 어셈블러: Python 3.10 이상, 추가 패키지 불필요.

실행: python3 assembler.py asm_example1.s
처리: 파일 읽기 -> 파싱 -> Pass 1(주소) -> Pass 2(인코딩) -> bin/lst 저장
기존 AI 생성 구현을 단일 파일로 합치고 파싱/패스 함수를 분리한 버전.
"""
from __future__ import annotations

import argparse
import re
import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Callable, Sequence

# ================================================================
# 1. 레지스터 표, 명령어 표, 실제 명령 인코딩
# ================================================================
class EncodingError(ValueError):
    """An instruction cannot be represented by the supported RV32 encoding."""


_ABI_NAMES = (
    "zero", "ra", "sp", "gp", "tp", "t0", "t1", "t2",
    "s0", "s1", "a0", "a1", "a2", "a3", "a4", "a5",
    "a6", "a7", "s2", "s3", "s4", "s5", "s6", "s7",
    "s8", "s9", "s10", "s11", "t3", "t4", "t5", "t6",
)
REGISTER_TABLE = {name: index for index, name in enumerate(_ABI_NAMES)}
REGISTER_TABLE.update({f"x{index}": index for index in range(32)})
REGISTER_TABLE["fp"] = 8

CSR_NUMBERS = {
    "mstatus": 0x300,
    "mie": 0x304,
    "mtvec": 0x305,
    "mscratch": 0x340,
    "mepc": 0x341,
    "mcause": 0x342,
    "mtval": 0x343,
    "mip": 0x344,
    "mhartid": 0xF14,
}

# Each entry contains funct3 and funct7, in that order.
_R_FORMAT = {
    "add": (0b000, 0b0000000),
    "sub": (0b000, 0b0100000),
    "sll": (0b001, 0b0000000),
    "slt": (0b010, 0b0000000),
    "sltu": (0b011, 0b0000000),
    "xor": (0b100, 0b0000000),
    "srl": (0b101, 0b0000000),
    "sra": (0b101, 0b0100000),
    "or": (0b110, 0b0000000),
    "and": (0b111, 0b0000000),
    "mul": (0b000, 0b0000001),
    "mulh": (0b001, 0b0000001),
    "mulhsu": (0b010, 0b0000001),
    "mulhu": (0b011, 0b0000001),
    "div": (0b100, 0b0000001),
    "divu": (0b101, 0b0000001),
    "rem": (0b110, 0b0000001),
    "remu": (0b111, 0b0000001),
}
_IMMEDIATE_FORMAT = {
    "addi": 0b000, "slti": 0b010, "sltiu": 0b011,
    "xori": 0b100, "ori": 0b110, "andi": 0b111,
}
_SHIFT_FORMAT = {
    "slli": (0b001, 0b0000000),
    "srli": (0b101, 0b0000000),
    "srai": (0b101, 0b0100000),
}
_LOAD_FORMAT = {"lb": 0b000, "lh": 0b001, "lw": 0b010,
                "lbu": 0b100, "lhu": 0b101}
_STORE_FORMAT = {"sb": 0b000, "sh": 0b001, "sw": 0b010}
_BRANCH_FORMAT = {"beq": 0b000, "bne": 0b001, "blt": 0b100,
                  "bge": 0b101, "bltu": 0b110, "bgeu": 0b111}
_CSR_REGISTER_FORMAT = {"csrrw": 0b001, "csrrs": 0b010,
                        "csrrc": 0b011}
_CSR_IMMEDIATE_FORMAT = {"csrrwi": 0b101, "csrrsi": 0b110,
                         "csrrci": 0b111}
_FIXED_FORMAT = {
    "ecall": 0x00000073,
    "ebreak": 0x00100073,
    "fence": 0x0FF0000F,
    "mret": 0x30200073,
    "wfi": 0x10500073,
}

SUPPORTED_MNEMONICS = frozenset(
    set(_R_FORMAT)
    | set(_IMMEDIATE_FORMAT)
    | set(_SHIFT_FORMAT)
    | set(_LOAD_FORMAT)
    | set(_STORE_FORMAT)
    | set(_BRANCH_FORMAT)
    | set(_CSR_REGISTER_FORMAT)
    | set(_CSR_IMMEDIATE_FORMAT)
    | set(_FIXED_FORMAT)
    | {"jalr", "lui", "auipc", "jal"}
)


def get_register_number(name: str) -> int:
    """Resolve an integer register's numeric or ABI name."""
    key = name.strip().lower()
    try:
        return REGISTER_TABLE[key]
    except KeyError:
        raise EncodingError(f"잘못된 레지스터: {name!r}") from None


def _operands(mnemonic: str, operands: Sequence[str], count: int) -> None:
    if len(operands) != count:
        raise EncodingError(
            f"{mnemonic}: 피연산자는 {count}개 필요하지만 {len(operands)}개입니다"
        )
    if any(not operand.strip() for operand in operands):
        raise EncodingError(f"{mnemonic}: 빈 피연산자가 있습니다")


def _value(expression: str, resolve: Callable[[str], int]) -> int:
    try:
        result = resolve(expression.strip())
    except EncodingError:
        raise
    except (ValueError, KeyError) as error:
        raise EncodingError(str(error)) from error
    if not isinstance(result, int) or isinstance(result, bool):
        raise EncodingError(f"정수 피연산자가 필요합니다: {expression!r}")
    return result


def _bounded(value: int, lower: int, upper: int, kind: str) -> int:
    if not lower <= value <= upper:
        raise EncodingError(
            f"{kind} 범위 초과: {value} (허용 범위 {lower}..{upper})"
        )
    return value


def _memory(operand: str, resolve: Callable[[str], int]) -> tuple[int, int]:
    """Return (rs1, signed offset) for an expression such as 12(sp)."""
    match = re.fullmatch(r"\s*(.*?)\(\s*([^()]+)\s*\)\s*", operand)
    if match is None:
        raise EncodingError(f"메모리 피연산자는 imm(rs1) 형식이어야 합니다: {operand!r}")
    offset_text, base_text = match.groups()
    rs1 = get_register_number(base_text)
    offset = _value(offset_text or "0", resolve)
    _bounded(offset, -2048, 2047, "메모리 오프셋")
    return rs1, offset


def _csr(operand: str, resolve: Callable[[str], int]) -> int:
    name = operand.strip().lower()
    value = CSR_NUMBERS[name] if name in CSR_NUMBERS else _value(operand, resolve)
    return _bounded(value, 0, 4095, "CSR 번호")


def _relative_offset(
    operand: str,
    pc: int,
    resolve: Callable[[str], int],
    target_is_address: Callable[[str], bool] | None,
    lower: int,
    upper: int,
    kind: str,
) -> int:
    target = _value(operand, resolve)
    # The default API interprets all resolved targets as absolute addresses.
    # A source parser can distinguish labels from numeric relative operands.
    is_address = target_is_address is None or target_is_address(operand)
    offset = target - pc if is_address else target
    _bounded(offset, lower, upper, kind)
    if offset % 2:
        raise EncodingError(f"{kind}은 짝수여야 합니다: {offset}")
    return offset


def _i_word(opcode: int, funct3: int, rd: int, rs1: int, immediate: int) -> int:
    return ((immediate & 0xFFF) << 20) | (rs1 << 15) | (funct3 << 12) | (rd << 7) | opcode


def encode_instruction(
    mnemonic: str,
    operands: list[str],
    pc: int,
    resolve: Callable[[str], int],
    *,
    target_is_address: Callable[[str], bool] | None = None,
) -> int:
    """Encode one real instruction, raising :class:`EncodingError` on failure.

    ``pc`` is the address of this instruction, not PC+4.  ``resolve`` evaluates
    constants and labels.  By default branch/jal targets are absolute addresses;
    provide ``target_is_address`` to return False for numeric relative offsets.

    Memory operands use ``offset(base)`` (or ``(base)`` for offset zero).
    Shift amounts and CSR immediates are unsigned five-bit fields.  U-type
    immediates accept either an unsigned 20-bit value or a signed 20-bit value;
    their encoded bit patterns are identical after masking.
    """
    mnemonic = mnemonic.strip().lower()

    if mnemonic in _R_FORMAT:
        _operands(mnemonic, operands, 3)
        rd, rs1, rs2 = map(get_register_number, operands)
        funct3, funct7 = _R_FORMAT[mnemonic]
        return (funct7 << 25) | (rs2 << 20) | (rs1 << 15) | (funct3 << 12) | (rd << 7) | 0x33

    if mnemonic in _IMMEDIATE_FORMAT:
        _operands(mnemonic, operands, 3)
        rd, rs1 = map(get_register_number, operands[:2])
        immediate = _value(operands[2], resolve)
        _bounded(immediate, -2048, 2047, "즉시값")
        return _i_word(0x13, _IMMEDIATE_FORMAT[mnemonic], rd, rs1, immediate)

    if mnemonic in _SHIFT_FORMAT:
        _operands(mnemonic, operands, 3)
        rd, rs1 = map(get_register_number, operands[:2])
        shift = _bounded(_value(operands[2], resolve), 0, 31, "시프트 크기")
        funct3, funct7 = _SHIFT_FORMAT[mnemonic]
        return _i_word(0x13, funct3, rd, rs1, (funct7 << 5) | shift)

    if mnemonic in _LOAD_FORMAT or mnemonic == "jalr":
        _operands(mnemonic, operands, 2)
        rd = get_register_number(operands[0])
        rs1, immediate = _memory(operands[1], resolve)
        opcode = 0x67 if mnemonic == "jalr" else 0x03
        funct3 = 0 if mnemonic == "jalr" else _LOAD_FORMAT[mnemonic]
        return _i_word(opcode, funct3, rd, rs1, immediate)

    if mnemonic in _STORE_FORMAT:
        _operands(mnemonic, operands, 2)
        rs2 = get_register_number(operands[0])
        rs1, immediate = _memory(operands[1], resolve)
        bits = immediate & 0xFFF
        return (
            ((bits >> 5) << 25) | (rs2 << 20) | (rs1 << 15)
            | (_STORE_FORMAT[mnemonic] << 12) | ((bits & 0x1F) << 7) | 0x23
        )

    if mnemonic in _BRANCH_FORMAT:
        _operands(mnemonic, operands, 3)
        rs1, rs2 = map(get_register_number, operands[:2])
        offset = _relative_offset(
            operands[2], pc, resolve, target_is_address,
            -4096, 4094, "분기 오프셋",
        )
        bits = offset & 0x1FFF
        return (
            (((bits >> 12) & 1) << 31) | (((bits >> 5) & 0x3F) << 25)
            | (rs2 << 20) | (rs1 << 15) | (_BRANCH_FORMAT[mnemonic] << 12)
            | (((bits >> 1) & 0xF) << 8) | (((bits >> 11) & 1) << 7) | 0x63
        )

    if mnemonic in ("lui", "auipc"):
        _operands(mnemonic, operands, 2)
        rd = get_register_number(operands[0])
        immediate = _bounded(_value(operands[1], resolve), -(1 << 19), (1 << 20) - 1, "U형 즉시값")
        opcode = 0x37 if mnemonic == "lui" else 0x17
        return ((immediate & 0xFFFFF) << 12) | (rd << 7) | opcode

    if mnemonic == "jal":
        _operands(mnemonic, operands, 2)
        rd = get_register_number(operands[0])
        offset = _relative_offset(
            operands[1], pc, resolve, target_is_address,
            -(1 << 20), (1 << 20) - 2, "점프 오프셋",
        )
        bits = offset & 0x1FFFFF
        return (
            (((bits >> 20) & 1) << 31) | (((bits >> 1) & 0x3FF) << 21)
            | (((bits >> 11) & 1) << 20) | (((bits >> 12) & 0xFF) << 12)
            | (rd << 7) | 0x6F
        )

    if mnemonic in _CSR_REGISTER_FORMAT or mnemonic in _CSR_IMMEDIATE_FORMAT:
        _operands(mnemonic, operands, 3)
        rd = get_register_number(operands[0])
        csr_number = _csr(operands[1], resolve)
        if mnemonic in _CSR_REGISTER_FORMAT:
            source = get_register_number(operands[2])
            funct3 = _CSR_REGISTER_FORMAT[mnemonic]
        else:
            source = _bounded(_value(operands[2], resolve), 0, 31, "CSR 즉시값")
            funct3 = _CSR_IMMEDIATE_FORMAT[mnemonic]
        return (csr_number << 20) | (source << 15) | (funct3 << 12) | (rd << 7) | 0x73

    if mnemonic in _FIXED_FORMAT:
        _operands(mnemonic, operands, 0)
        return _FIXED_FORMAT[mnemonic]

    raise EncodingError(f"지원하지 않는 CPU 명령: {mnemonic!r}")


# ================================================================
# 2. 메모리 배치 상수 및 내부 자료 구조
# ================================================================
TEXT_START = 0x00010000
STACK_TOP = 0x00040000
SECTIONS = (".text", ".data", ".bss")
BUILTINS = {"TEXT_START", "_data_start", "_bss_start", "_bss_end", "_stack_top"}
MAX_SECTION_SIZE = 64 * 1024 * 1024
NAME = re.compile(r"[A-Za-z_.][A-Za-z0-9_.]*\Z")
LABEL = re.compile(r"^([A-Za-z_.][A-Za-z0-9_.]*)\s*:\s*")
DIRECTIVES = set(SECTIONS) | {
    ".equ", ".globl", ".global", ".byte", ".half", ".word",
    ".ascii", ".asciz", ".space", ".align",
}
PSEUDOS = {
    "li", "la", "mv", "nop", "not", "neg", "j", "jr", "call", "ret",
    "beqz", "bnez", "bgt", "ble", "bgtu", "bleu", "bltz", "bgtz",
    "blez", "bgez", "csrr", "csrw", "csrs", "csrc", "csrwi", "csrsi", "csrci",
}


class AssemblyError(ValueError):
    """A source error, normally including its filename and line number."""


class UndefinedSymbol(AssemblyError):
    pass


@dataclass
class Statement:
    line: int
    source: str
    label: str | None
    op: str
    args: list[str]
    section: str = ".text"
    offset: int = 0
    size: int = 0


@dataclass
class AssemblyResult:
    image: bytes
    listing: str
    symbols: dict[str, int]
    section_sizes: dict[str, int]
    section_bases: dict[str, int]
    expanded: list[tuple[int, str, list[str], int]] = field(default_factory=list)


# ================================================================
# 3. 문법 분석: 주석, 피연산자, 문자와 문자열
# ================================================================
def strip_comment(text: str) -> str:
    quote = ""
    escaped = False
    for index, char in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "#":
            return text[:index]
    if quote:
        raise AssemblyError("닫히지 않은 따옴표입니다")
    return text


def split_operands(text: str) -> list[str]:
    if not text.strip():
        return []
    result: list[str] = []
    start = 0
    depth = 0
    quote = ""
    escaped = False
    for index, char in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                raise AssemblyError("괄호의 짝이 맞지 않습니다")
        elif char == "," and depth == 0:
            result.append(text[start:index].strip())
            start = index + 1
    if depth or quote:
        raise AssemblyError("괄호 또는 따옴표의 짝이 맞지 않습니다")
    result.append(text[start:].strip())
    if any(not item for item in result):
        raise AssemblyError("빈 피연산자가 있습니다")
    return result


def quoted_bytes(text: str, quote: str) -> bytes:
    """Decode byte strings without eval; support the assignment and examples."""
    if len(text) < 2 or text[0] != quote or text[-1] != quote:
        raise AssemblyError(f"{quote}로 둘러싼 리터럴이 필요합니다: {text!r}")
    inner = text[1:-1]
    result = bytearray()
    index = 0
    escapes = {"n": 10, "r": 13, "t": 9, "b": 8, "a": 7, "f": 12,
               "v": 11, "\\": 92, '"': 34, "'": 39}
    while index < len(inner):
        char = inner[index]
        index += 1
        if char == quote:
            raise AssemblyError("문자열 내부의 따옴표는 이스케이프해야 합니다")
        if char != "\\":
            value = ord(char)
        else:
            if index == len(inner):
                raise AssemblyError("완성되지 않은 이스케이프입니다")
            char = inner[index]
            index += 1
            if char in escapes:
                value = escapes[char]
            elif char in "01234567":
                digits = char
                while index < len(inner) and len(digits) < 3 and inner[index] in "01234567":
                    digits += inner[index]
                    index += 1
                value = int(digits, 8)
            elif char == "x":
                digits = inner[index:index + 2]
                if not re.fullmatch(r"[0-9A-Fa-f]{2}", digits):
                    raise AssemblyError("\\x 이스케이프에는 16진수 두 자리가 필요합니다")
                value = int(digits, 16)
                index += 2
            else:
                raise AssemblyError(f"지원하지 않는 이스케이프: \\{char}")
        if not 0 <= value <= 255:
            raise AssemblyError("문자/문자열은 1바이트 문자만 지원합니다")
        result.append(value)
    return bytes(result)


# ================================================================
# 4. 숫자, 심볼, 상수 수식 계산
# ================================================================
_TOKEN = re.compile(
    r"\s*(?:(0[xX][0-9a-fA-F]+|0[bB][01]+|[0-9]+)|"
    r"('(?:[^'\\]|\\.)*')|([A-Za-z_.][A-Za-z0-9_.]*)|(<<|>>|[()+\-*/%&|^~]))"
)
_PRECEDENCE = {"|": 1, "^": 2, "&": 3, "<<": 4, ">>": 4,
               "+": 5, "-": 5, "*": 6, "/": 6, "%": 6}


def expression_tokens(text: str) -> list[tuple[str, str]]:
    text = text.strip()
    if not text:
        raise AssemblyError("빈 수식입니다")
    result = []
    index = 0
    while index < len(text):
        match = _TOKEN.match(text, index)
        if not match:
            raise AssemblyError(f"수식을 해석할 수 없습니다: {text[index:]!r}")
        number, character, symbol, operator = match.groups()
        if number is not None:
            result.append(("number", number))
        elif character is not None:
            result.append(("character", character))
        elif symbol is not None:
            result.append(("symbol", symbol))
        else:
            result.append(("operator", operator))
        index = match.end()
    return result


def evaluate(text: str, lookup: Callable[[str], int]) -> int:
    tokens = expression_tokens(text)
    position = 0

    def primary() -> int:
        nonlocal position
        if position == len(tokens):
            raise AssemblyError("수식의 피연산자가 부족합니다")
        kind, value = tokens[position]
        position += 1
        if kind == "number":
            return int(value, 16 if value.lower().startswith("0x") else
                       2 if value.lower().startswith("0b") else 10)
        if kind == "character":
            decoded = quoted_bytes(value, "'")
            if len(decoded) != 1:
                raise AssemblyError("문자 상수는 정확히 한 바이트여야 합니다")
            return decoded[0]
        if kind == "symbol":
            return lookup(value)
        if value in ("+", "-", "~"):
            operand = primary()
            return operand if value == "+" else -operand if value == "-" else ~operand
        if value == "(":
            result = binary(1)
            if position == len(tokens) or tokens[position][1] != ")":
                raise AssemblyError("닫는 괄호가 필요합니다")
            position += 1
            return result
        raise AssemblyError(f"잘못된 수식 토큰: {value!r}")

    def binary(minimum: int) -> int:
        nonlocal position
        left = primary()
        while position < len(tokens):
            operator = tokens[position][1]
            precedence = _PRECEDENCE.get(operator, 0)
            if precedence < minimum:
                break
            position += 1
            right = binary(precedence + 1)
            if operator == "+":
                left += right
            elif operator == "-":
                left -= right
            elif operator == "*":
                left *= right
            elif operator in ("/", "%"):
                if right == 0:
                    raise AssemblyError("수식에서 0으로 나눌 수 없습니다")
                quotient = abs(left) // abs(right)
                if (left < 0) != (right < 0):
                    quotient = -quotient
                left = quotient if operator == "/" else left - quotient * right
            elif operator in ("<<", ">>"):
                if not 0 <= right <= 1024:
                    raise AssemblyError("수식의 시프트 크기는 0..1024여야 합니다")
                left = left << right if operator == "<<" else left >> right
            elif operator == "&":
                left &= right
            elif operator == "|":
                left |= right
            elif operator == "^":
                left ^= right
        return left

    result = binary(1)
    if position != len(tokens):
        raise AssemblyError(f"수식 뒤에 불필요한 내용이 있습니다: {text!r}")
    return result


def require_args(statement: Statement, count: int) -> None:
    if len(statement.args) != count:
        raise AssemblyError(f"{statement.op}: 피연산자 {count}개가 필요합니다")


def contextual(filename: str, statement: Statement, error: Exception) -> AssemblyError:
    return AssemblyError(f"{filename}:{statement.line}: {error}\n    {statement.source.strip()}")


# ================================================================
# 5. 소스 파싱 및 심볼 정의
# ================================================================
def parse_line(raw: str, line_number: int = 1) -> Statement:
    """한 줄에서 주석을 제거하고 라벨, 명령어, 피연산자를 나눈다."""
    statement = Statement(line_number, raw, None, "", [])
    text = strip_comment(raw).strip()
    match = LABEL.match(text)
    if match:
        statement.label = match[1]
        text = text[match.end():]
    if text:
        pieces = text.split(None, 1)
        statement.op = pieces[0].lower()
        statement.args = split_operands(pieces[1] if len(pieces) == 2 else "")
        if statement.op.startswith("."):
            if statement.op not in DIRECTIVES:
                raise AssemblyError(f"지원하지 않는 지시어: {statement.op}")
        elif statement.op not in SUPPORTED_MNEMONICS | PSEUDOS:
            raise AssemblyError(f"지원하지 않는 명령: {statement.op}")
    return statement


def parse(source: str, filename: str) -> tuple[list[Statement], dict[str, str], set[str]]:
    statements: list[Statement] = []
    equs: dict[str, str] = {}
    globals_: set[str] = set()
    defined = set(BUILTINS)
    for line_number, raw in enumerate(source.splitlines(), 1):
        statement = Statement(line_number, raw, None, "", [])
        try:
            statement = parse_line(raw, line_number)
            if statement.label:
                if statement.label in defined:
                    raise AssemblyError(f"중복/예약 심볼: {statement.label}")
                defined.add(statement.label)
            if statement.op == ".equ":
                require_args(statement, 2)
                name, expression = statement.args
                if not NAME.fullmatch(name):
                    raise AssemblyError(f"잘못된 심볼 이름: {name!r}")
                if name in defined:
                    raise AssemblyError(f"중복/예약 심볼: {name}")
                defined.add(name)
                equs[name] = expression
            elif statement.op in (".globl", ".global"):
                if not statement.args or any(not NAME.fullmatch(x) for x in statement.args):
                    raise AssemblyError(".globl/.global에는 심볼 이름이 필요합니다")
                globals_.update(statement.args)
            statements.append(statement)
        except (AssemblyError, ValueError) as error:
            raise contextual(filename, statement, error) from None
    return statements, equs, globals_


def resolver(symbols: dict[str, int], equs: dict[str, str]) -> Callable[[str], int]:
    active: set[str] = set()
    cache: dict[str, int] = {}

    def lookup(name: str) -> int:
        if name in equs:
            if name in cache:
                return cache[name]
            if name in active:
                raise AssemblyError(f"순환 .equ 정의: {name}")
            active.add(name)
            try:
                value = evaluate(equs[name], lookup)
            finally:
                active.remove(name)
            cache[name] = value
            return value
        if name in symbols:
            return symbols[name]
        raise UndefinedSymbol(f"미정의 심볼: {name}")

    return lambda expression: evaluate(expression, lookup)


def li_value(value: int) -> int:
    if not -(1 << 31) <= value <= (1 << 32) - 1:
        raise AssemblyError(f"li의 값은 32비트 범위여야 합니다: {value}")
    return value


def align_up(value: int, alignment: int) -> int:
    return (value + alignment - 1) // alignment * alignment


# ================================================================
# 6. Pass 1: 섹션 크기 및 라벨 주소 계산
# ================================================================
def first_pass(statements: list[Statement], equs: dict[str, str], filename: str):
    previous = {"TEXT_START": TEXT_START, "_stack_top": STACK_TOP}
    old_sizes: tuple[int, ...] | None = None
    for _iteration in range(64):
        counters = dict.fromkeys(SECTIONS, 0)
        section = ".text"
        label_offsets: dict[str, tuple[str, int]] = {}
        resolve = resolver(previous, equs)
        # Space/alignment sizes are constants, not address-dependent quantities.
        constant = resolver({}, equs)
        for statement in statements:
            try:
                statement.section = section
                statement.offset = counters[section]
                statement.size = 0
                if statement.label:
                    label_offsets[statement.label] = (section, counters[section])
                op = statement.op
                if op in SECTIONS:
                    require_args(statement, 0)
                    section = op
                elif not op or op in (".equ", ".globl", ".global"):
                    pass
                elif op in (".space", ".align"):
                    require_args(statement, 1)
                    value = constant(statement.args[0])
                    if value < 0:
                        raise AssemblyError(f"{op}: 음수는 허용하지 않습니다")
                    if op == ".space":
                        statement.size = value
                    else:
                        if value > 31:
                            raise AssemblyError(".align의 지수는 0..31이어야 합니다")
                        # All segment bases are 16-aligned; larger alignment is
                        # measured from each segment's actual absolute base.
                        base = (TEXT_START if section == ".text" else
                                previous.get("_data_start" if section == ".data" else "_bss_start", TEXT_START))
                        current = base + counters[section]
                        statement.size = align_up(current, 1 << value) - current
                elif op.startswith("."):
                    if section == ".bss":
                        raise AssemblyError(".bss에는 값을 저장할 수 없습니다 (.space/.align 사용)")
                    if not statement.args:
                        raise AssemblyError(f"{op}: 값이 필요합니다")
                    if op in (".byte", ".half", ".word"):
                        statement.size = {".byte": 1, ".half": 2, ".word": 4}[op] * len(statement.args)
                    elif op in (".ascii", ".asciz"):
                        statement.size = sum(len(quoted_bytes(arg, '"')) + (op == ".asciz")
                                             for arg in statement.args)
                else:
                    if section == ".bss":
                        raise AssemblyError(".bss에는 명령을 넣을 수 없습니다")
                    statement.size = 8 if op == "la" else 4
                    if op in ("li", "la"):
                        require_args(statement, 2)
                    if op == "li":
                        try:
                            value = li_value(resolve(statement.args[1]))
                            statement.size = 4 if -2048 <= value <= 2047 else 8
                        except UndefinedSymbol:
                            statement.size = 8
                counters[statement.section] += statement.size
                if counters[statement.section] > MAX_SECTION_SIZE:
                    raise AssemblyError("한 영역의 최대 크기(64 MiB)를 초과했습니다")
            except (AssemblyError, ValueError) as error:
                raise contextual(filename, statement, error) from None
        bases = {".text": TEXT_START}
        bases[".data"] = align_up(TEXT_START + counters[".text"], 16)
        bases[".bss"] = align_up(bases[".data"] + counters[".data"], 16)
        symbols = {"TEXT_START": TEXT_START, "_stack_top": STACK_TOP,
                   "_data_start": bases[".data"], "_bss_start": bases[".bss"],
                   "_bss_end": bases[".bss"] + counters[".bss"]}
        symbols.update({name: bases[segment] + offset
                        for name, (segment, offset) in label_offsets.items()})
        resolve_final = resolver(symbols, equs)
        for statement in statements:
            if statement.op == ".equ":
                try:
                    symbols[statement.args[0]] = resolve_final(statement.args[0])
                except (ValueError, KeyError) as error:
                    raise contextual(filename, statement, error) from None
        sizes = tuple(statement.size for statement in statements)
        if symbols == previous and sizes == old_sizes:
            return symbols, bases, counters, label_offsets
        previous, old_sizes = symbols, sizes
    raise AssemblyError("주소와 명령 크기가 수렴하지 않습니다: 주소에 의존하는 수식을 확인하세요")


# ================================================================
# 7. 가상 명령을 실제 명령으로 변환
# ================================================================
def expand(statement: Statement, pc: int, resolve: Callable[[str], int]):
    op, args = statement.op, statement.args
    if op == "li":
        require_args(statement, 2)
        rd, value = args[0], li_value(resolve(args[1]))
        if -2048 <= value <= 2047:
            return [("addi", [rd, "x0", str(value)])]
        hi = (value + 0x800) >> 12
        lo = value - (hi << 12)
        return [("lui", [rd, str(hi & 0xFFFFF)]), ("addi", [rd, rd, str(lo)])]
    if op == "la":
        require_args(statement, 2)
        rd = args[0]
        target = resolve(args[1])
        if not 0 <= target <= 0xFFFFFFFF:
            raise AssemblyError(f"la 대상 주소는 0..0xFFFFFFFF 범위여야 합니다: {target}")
        delta = target - pc
        hi = (delta + 0x800) >> 12
        lo = delta - (hi << 12)
        return [("auipc", [rd, str(hi & 0xFFFFF)]), ("addi", [rd, rd, str(lo)])]
    if op == "nop":
        require_args(statement, 0)
        return [("addi", ["x0", "x0", "0"])]
    if op in ("mv", "not", "neg"):
        require_args(statement, 2)
        rd, rs = args
        return [("addi", [rd, rs, "0"])] if op == "mv" else \
               [("xori", [rd, rs, "-1"])] if op == "not" else \
               [("sub", [rd, "x0", rs])]
    if op in ("j", "call") or (op == "jal" and len(args) == 1):
        require_args(statement, 1)
        return [("jal", ["x0" if op == "j" else "ra", args[0]])]
    if op in ("jr", "ret"):
        require_args(statement, 1 if op == "jr" else 0)
        return [("jalr", ["x0", f"0({args[0] if op == 'jr' else 'ra'})"])]
    if op in ("beqz", "bnez", "bltz", "bgtz", "blez", "bgez"):
        require_args(statement, 2)
        rs, target = args
        base, left, right = {
            "beqz": ("beq", rs, "x0"), "bnez": ("bne", rs, "x0"),
            "bltz": ("blt", rs, "x0"), "bgtz": ("blt", "x0", rs),
            "blez": ("bge", "x0", rs), "bgez": ("bge", rs, "x0"),
        }[op]
        return [(base, [left, right, target])]
    if op in ("bgt", "ble", "bgtu", "bleu"):
        require_args(statement, 3)
        base = {"bgt": "blt", "ble": "bge", "bgtu": "bltu", "bleu": "bgeu"}[op]
        return [(base, [args[1], args[0], args[2]])]
    if op == "csrr":
        require_args(statement, 2)
        return [("csrrs", [args[0], args[1], "x0"])]
    if op in ("csrw", "csrs", "csrc", "csrwi", "csrsi", "csrci"):
        require_args(statement, 2)
        base = {"csrw": "csrrw", "csrs": "csrrs", "csrc": "csrrc",
                "csrwi": "csrrwi", "csrsi": "csrrsi", "csrci": "csrrci"}[op]
        return [(base, ["x0", args[0], args[1]])]
    return [(op, args)]


# ================================================================
# 8. 전체 어셈블 및 Pass 2: 기계어와 데이터 생성
# ================================================================
def assemble(source: str, filename: str = "<input>") -> AssemblyResult:
    statements, equs, globals_ = parse(source, filename)
    symbols, bases, sizes, label_offsets = first_pass(statements, equs, filename)
    return second_pass(statements, equs, globals_, symbols, bases, sizes, label_offsets, filename)


def second_pass(statements, equs, globals_, symbols, bases, sizes, label_offsets, filename):
    """확정된 주소를 사용해 명령어와 데이터를 바이트로 변환한다."""
    resolve = resolver(symbols, equs)
    for name in globals_:
        if name not in symbols:
            raise AssemblyError(f"{filename}: 미정의 공개 심볼: {name}")

    def is_address(expression: str, seen: set[str] | None = None) -> bool:
        seen = set() if seen is None else seen
        for kind, name in expression_tokens(expression):
            if kind != "symbol":
                continue
            if name in label_offsets or name in BUILTINS:
                return True
            if name in equs and name not in seen:
                if is_address(equs[name], seen | {name}):
                    return True
        return False

    buffers = {section: bytearray(sizes[section]) for section in (".text", ".data")}
    listing = ["ADDRESS   MACHINE / BYTES    SOURCE", "=" * 78]
    expanded: list[tuple[int, str, list[str], int]] = []
    for statement in statements:
        try:
            op, args = statement.op, statement.args
            if not statement.size:
                continue
            address = bases[statement.section] + statement.offset
            if statement.section == ".bss":
                listing.append(f"{address:08X}  <reserve {statement.size} bytes>  {statement.source.strip()}")
                continue
            if not op.startswith("."):
                if address % 4:
                    raise AssemblyError("명령어 주소가 4바이트 경계에 정렬되지 않았습니다")
                instructions = expand(statement, address, resolve)
                if 4 * len(instructions) != statement.size:
                    raise AssemblyError("내부 오류: 가상명령 크기와 주소 계산이 일치하지 않습니다")
                data = bytearray()
                for index, (mnemonic, operands) in enumerate(instructions):
                    pc = address + index * 4
                    word = encode_instruction(mnemonic, operands, pc, resolve, target_is_address=is_address)
                    data.extend(struct.pack("<I", word))
                    expanded.append((pc, mnemonic, operands, word))
                    readable = f"{mnemonic} {', '.join(operands)}".rstrip()
                    suffix = f"  # L{statement.line}: {statement.source.strip()}" if index == 0 else "  # expansion"
                    listing.append(f"{pc:08X}  {word:08X}          {readable}{suffix}")
            elif op in (".byte", ".half", ".word"):
                width = {".byte": 1, ".half": 2, ".word": 4}[op]
                if address % width:
                    raise AssemblyError(f"{op}: 주소가 {width}바이트 경계에 정렬되지 않았습니다")
                data = bytearray()
                lower, upper = -(1 << (width * 8 - 1)), (1 << (width * 8)) - 1
                for arg in args:
                    value = resolve(arg)
                    if not lower <= value <= upper:
                        raise AssemblyError(f"{op} 값 범위 초과: {value} (허용 {lower}..{upper})")
                    data.extend((value & upper).to_bytes(width, "little"))
            elif op in (".ascii", ".asciz"):
                data = b"".join(quoted_bytes(arg, '"') + (b"\0" if op == ".asciz" else b"") for arg in args)
            else:
                data = bytes(statement.size)
            if len(data) != statement.size:
                raise AssemblyError("내부 오류: 데이터 크기가 주소 계산과 일치하지 않습니다")
            buffers[statement.section][statement.offset:statement.offset + statement.size] = data
            if op.startswith("."):
                preview = bytes(data[:16]).hex(" ").upper()
                if len(data) > 16:
                    preview += f" ... ({len(data)} bytes)"
                listing.append(f"{address:08X}  {preview:<20} {statement.source.strip()}")
        except (ValueError, KeyError, OverflowError) as error:
            raise contextual(filename, statement, error) from None
    padding = bases[".data"] - (TEXT_START + sizes[".text"])
    image = bytes(buffers[".text"]) + bytes(padding) + bytes(buffers[".data"])
    listing.extend(["", f"TEXT {sizes['.text']} bytes; ALIGNMENT {padding} bytes; DATA {sizes['.data']} bytes; BSS {sizes['.bss']} bytes (not in file)", "", "SYMBOLS", "NAME                         VALUE     SECTION GLOBAL"])
    for name, value in sorted(symbols.items(), key=lambda item: (item[1], item[0])):
        segment = label_offsets[name][0][1].upper() if name in label_offsets else "="
        listing.append(f"{name:<28} {value & 0xFFFFFFFF:08X}  {segment:>3}     {'G' if name in globals_ else ''}")
    return AssemblyResult(image, "\n".join(listing) + "\n", symbols, sizes, bases, expanded)


# ================================================================
# 9. 파일 입력 및 결과 출력
# ================================================================
def read_source(filename):
    """입력 어셈블리 파일 전체를 읽는다."""
    return Path(filename).read_text(encoding="utf-8-sig")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RV32IM + Zicsr source to raw binary (base 0x10000)")
    parser.add_argument("source", type=Path, help="input .s file")
    parser.add_argument("-o", "--output", type=Path, help="output .bin (default: input stem)")
    parser.add_argument("--listing", type=Path, help="output .lst (default: output stem)")
    parser.add_argument("--no-listing", action="store_true", help="do not produce a listing")
    args = parser.parse_args(argv)
    output = args.output or args.source.with_suffix(".bin")
    listing_path = args.listing or output.with_suffix(".lst")
    try:
        source_path = args.source.resolve()
        targets = [output.resolve()] + ([] if args.no_listing else [listing_path.resolve()])
        if source_path in targets or len(targets) != len(set(targets)):
            raise AssemblyError("입력·바이너리·리스팅 경로는 서로 달라야 합니다")
        result = assemble(read_source(args.source), str(args.source))
        # No output is opened until every source line has been validated.
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(result.image)
        if not args.no_listing:
            listing_path.parent.mkdir(parents=True, exist_ok=True)
            listing_path.write_text(result.listing, encoding="utf-8")
        print(f"OK: {args.source} -> {output} ({len(result.image)} bytes, load/PC=0x{TEXT_START:08X})")
        if not args.no_listing:
            print(f"Listing: {listing_path}")
        return 0
    except (OSError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
