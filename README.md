# RV32IM Assembler

- 소프트웨어학과 이승준 (20223119)

## 프로젝트 소개

RISC-V 어셈블리 파일(.s)을 읽어서 CPUlator에서 실행할 수 있는 바이너리 파일(.bin)로 변환하는 어셈블러이다. Python으로 구현했으며, RV32IM 명령어와 CSR 명령어, 가상 명령어, 어셈블러 지시어를 처리하도록 구성하였다.

## 파일 구성

| 파일 | 설명 |
| --- | --- |
| `assembler.py` | 어셈블러 구현 코드 |
| `examples/asm_example1.s` | 스톱워치 예제 |
| `examples/asm_example2.s` | 반응 속도 측정기 예제 |
| `examples/asm_example3.s` | VGA 공 튀기기 예제 |
| `examples/asm_example4.s` | UART 명령어 해석기 예제 |
| `PROCESS.md` | 구현 과정 및 수정한 내용 |
| `RESULT.md` | 예제별 검증 결과 및 오류 처리 확인 |
| `AI_PROMPT.md` | AI 사용 및 검증 프롬프트 기록 |

## 실행 방법

Python 3.10 이상을 사용하며, 별도의 패키지 설치는 필요하지 않다. 프로젝트 폴더에서 다음 명령을 실행한다.

```bash
python3 assembler.py examples/asm_example1.s
python3 assembler.py examples/asm_example2.s
python3 assembler.py examples/asm_example3.s
python3 assembler.py examples/asm_example4.s
```

예제 파일을 `assembler.py`와 같은 폴더에 두었다면 `examples/`를 제외하고 실행하면 된다.

실행하면 입력 파일과 같은 위치에 `.bin`과 `.lst` 파일이 생성된다. `.bin`은 실제 기계어와 데이터가 들어 있는 파일이고, `.lst`는 명령어별 주소와 기계어, 심볼 테이블을 확인하기 위한 파일이다.

## 어셈블러 동작 방식

1. `read_source()`로 소스 파일을 읽는다.
2. `parse()`와 `parse_line()`에서 주석을 제외하고 라벨, 명령어, 피연산자, 지시어 등을 구분한다.
3. `first_pass()`에서 각 명령어의 크기와 라벨의 주소를 계산하고 심볼 테이블을 만든다.
4. `second_pass()`에서 확정된 주소를 이용해 가상 명령어를 실제 명령어로 변환하고, `encode_instruction()`을 통해 32비트 기계어를 생성한다.
5. 기계어와 데이터를 리틀 엔디언 방식으로 저장하여 `.bin`을 생성한다. 중간에 오류가 있으면 새 바이너리 파일을 생성하지 않는다.

명령어는 R, I, S, B, U, J-type으로 구분하여 각 형식에 맞는 비트 위치에 값을 넣는 방식으로 처리하였다. `.text`는 `0x00010000`에서 시작하며, `.data`와 `.bss`의 시작 주소는 16바이트 경계에 맞춘다. `.bss`는 주소와 크기만 계산하고 바이너리에는 포함하지 않는다.

## CPUlator 실행 방법

1. [CPUlator RISC-V DE10-Lite](https://cpulator.01xz.net/?sys=rv32-de10-lite)에 접속한다.
2. Memory의 파일 불러오기 기능을 이용하여 생성한 `.bin` 파일을 Raw 형식으로 로드한다. 시작 주소는 `0x00010000`으로 설정한다.
3. Registers의 PC를 `0x00010000`으로 설정하고 Continue를 눌러 실행한다.
4. 예제에 따라 HEX, KEY, 스위치, LED, VGA, JTAG UART 등을 조작하여 동작을 확인한다.

CPUlator의 자체 어셈블러가 아닌 위에서 생성한 바이너리를 로드하여 검증한다.
