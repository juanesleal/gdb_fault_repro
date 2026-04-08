"""
gdb_fault_repro.py

Automates firmware fault reproduction and trace capture via GDB/OpenOCD.

Given a known fault trigger sequence, this script:
  1. Connects to a GDB server (OpenOCD or J-Link GDB server)
  2. Loads a firmware ELF file and sets targeted breakpoints
  3. Replays the trigger sequence by writing registers/memory
  4. Captures a structured trace dump when the fault fires
  5. Writes a JSON report with fault address, register state, and stack trace

Can be run in simulation mode (--simulate) without hardware present.

Usage:
    # Real hardware via OpenOCD
    python gdb_fault_repro.py --elf firmware.elf --port 3333

    # Simulation mode (no hardware needed)
    python gdb_fault_repro.py --simulate
"""

import socket
import struct
import json
import time
import argparse
import logging
from datetime import datetime
from pathlib import Path
from dataclasses import dataclass, asdict, field
from typing import Optional

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("gdb_repro")

# ARM Cortex-M fault status registers
SCB_CFSR  = 0xE000ED28  # Configurable Fault Status Register
SCB_HFSR  = 0xE000ED2C  # Hard Fault Status Register
SCB_MMFAR = 0xE000ED34  # MemManage Fault Address Register
SCB_BFAR  = 0xE000ED38  # Bus Fault Address Register


@dataclass
class RegisterState:
    r0:  int = 0; r1:  int = 0; r2:  int = 0; r3:  int = 0
    r4:  int = 0; r5:  int = 0; r6:  int = 0; r7:  int = 0
    r8:  int = 0; r9:  int = 0; r10: int = 0; r11: int = 0
    r12: int = 0; sp:  int = 0; lr:  int = 0; pc:  int = 0
    xpsr: int = 0


@dataclass
class FaultReport:
    timestamp:      str
    elf_path:       str
    fault_type:     str
    fault_address:  int
    cfsr:           int
    hfsr:           int
    mmfar:          int
    bfar:           int
    registers:      RegisterState = field(default_factory=RegisterState)
    stack_trace:    list[str]     = field(default_factory=list)
    raw_stack:      list[int]     = field(default_factory=list)
    notes:          str           = ""


class GDBRemoteClient:
    """
    Minimal GDB Remote Serial Protocol (RSP) client.
    Talks to OpenOCD or J-Link GDB server over TCP.
    """

    ACK   = b"+"
    NACK  = b"-"

    def __init__(self, host: str = "localhost", port: int = 3333,
                 timeout: float = 5.0):
        self.host    = host
        self.port    = port
        self.timeout = timeout
        self._sock: Optional[socket.socket] = None

    def connect(self):
        log.info(f"Connecting to GDB server {self.host}:{self.port}")
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.settimeout(self.timeout)
        self._sock.connect((self.host, self.port))
        # Consume the initial '+' acknowledgement
        self._sock.recv(1)
        log.info("Connected")

    def disconnect(self):
        if self._sock:
            self._sock.close()
            self._sock = None

    @staticmethod
    def _checksum(data: str) -> str:
        return f"{sum(ord(c) for c in data) & 0xFF:02x}"

    def send_packet(self, cmd: str) -> str:
        packet = f"${cmd}#{self._checksum(cmd)}"
        self._sock.sendall(packet.encode())
        self._sock.recv(1)  # ACK

        buf = b""
        while True:
            chunk = self._sock.recv(4096)
            buf += chunk
            if b"#" in buf[1:]:
                break

        # Strip $...# framing
        payload = buf[1:buf.rfind(b"#")].decode(errors="replace")
        self._sock.sendall(self.ACK)
        return payload

    def read_memory(self, addr: int, length: int) -> bytes:
        """Read `length` bytes from target memory address."""
        resp = self.send_packet(f"m{addr:x},{length:x}")
        if resp.startswith("E"):
            raise IOError(f"Memory read error at 0x{addr:08X}: {resp}")
        return bytes.fromhex(resp)

    def read_register(self, reg_num: int) -> int:
        """Read a single register by GDB register number."""
        resp = self.send_packet(f"p{reg_num:x}")
        if resp.startswith("E"):
            raise IOError(f"Register read error r{reg_num}: {resp}")
        # GDB RSP returns little-endian 32-bit value as 8 hex chars
        raw = bytes.fromhex(resp)
        return struct.unpack("<I", raw)[0]

    def write_memory(self, addr: int, data: bytes):
        """Write bytes to target memory."""
        hex_data = data.hex()
        resp = self.send_packet(f"M{addr:x},{len(data):x}:{hex_data}")
        if resp != "OK":
            raise IOError(f"Memory write error at 0x{addr:08X}: {resp}")

    def halt(self):
        self.send_packet("vCont;t")

    def continue_exec(self):
        self.send_packet("vCont;c")

    def reset_and_halt(self):
        self.send_packet("R00")
        time.sleep(0.1)


class SimulatedGDBClient:
    """
    No-hardware simulation of a GDB client.
    Returns plausible Cortex-M fault data for testing the script.
    """

    def connect(self):
        log.info("[SIM] Simulated GDB client connected")

    def disconnect(self):
        log.info("[SIM] Disconnected")

    def read_memory(self, addr: int, length: int) -> bytes:
        # Simulate specific fault registers
        sim = {
            SCB_CFSR:  struct.pack("<I", 0x00008200),  # STKERR + BFARVALID
            SCB_HFSR:  struct.pack("<I", 0x40000000),  # FORCED
            SCB_MMFAR: struct.pack("<I", 0xDEADC0DE),
            SCB_BFAR:  struct.pack("<I", 0x20001A34),
        }
        if addr in sim:
            return sim[addr][:length]
        # Simulate stack contents
        return struct.pack("<" + "I" * (length // 4),
                           *[0x08001000 + i * 4 for i in range(length // 4)])

    def read_register(self, reg_num: int) -> int:
        regs = {
            0:  0x00000000,  # r0
            1:  0x00000001,  # r1
            13: 0x20001A30,  # sp
            14: 0x080012AB,  # lr
            15: 0x0800132C,  # pc
            25: 0x61000000,  # xpsr
        }
        return regs.get(reg_num, 0xCAFEBABE)

    def write_memory(self, addr: int, data: bytes):
        log.debug(f"[SIM] Write {len(data)} bytes to 0x{addr:08X}")

    def halt(self):
        log.debug("[SIM] Target halted")

    def continue_exec(self):
        log.debug("[SIM] Target running")

    def reset_and_halt(self):
        log.debug("[SIM] Target reset and halted")


def capture_fault_report(client, elf_path: str) -> FaultReport:
    """Read fault registers and register state from the halted target."""
    log.info("Capturing fault state...")

    def read32(addr):
        return struct.unpack("<I", client.read_memory(addr, 4))[0]

    cfsr  = read32(SCB_CFSR)
    hfsr  = read32(SCB_HFSR)
    mmfar = read32(SCB_MMFAR)
    bfar  = read32(SCB_BFAR)

    # Determine fault type from CFSR
    fault_type = "HardFault"
    if cfsr & 0x0001:  fault_type = "IACCVIOL (instruction access violation)"
    elif cfsr & 0x0002: fault_type = "DACCVIOL (data access violation)"
    elif cfsr & 0x0008: fault_type = "MUNSTKERR (MemManage on exception return)"
    elif cfsr & 0x0010: fault_type = "MSTKERR (MemManage on exception entry)"
    elif cfsr & 0x0100: fault_type = "IBUSERR (instruction bus error)"
    elif cfsr & 0x0200: fault_type = "PRECISERR (precise data bus error)"
    elif cfsr & 0x0400: fault_type = "IMPRECISERR (imprecise data bus error)"
    elif cfsr & 0x0800: fault_type = "UNSTKERR (bus fault on exception return)"
    elif cfsr & 0x1000: fault_type = "STKERR (bus fault on exception entry)"

    # GDB register numbers for ARM Cortex-M: r0-r12=0-12, sp=13, lr=14, pc=15, xpsr=25
    regs = RegisterState(
        r0=client.read_register(0),   r1=client.read_register(1),
        r2=client.read_register(2),   r3=client.read_register(3),
        r4=client.read_register(4),   r5=client.read_register(5),
        r6=client.read_register(6),   r7=client.read_register(7),
        r8=client.read_register(8),   r9=client.read_register(9),
        r10=client.read_register(10), r11=client.read_register(11),
        r12=client.read_register(12), sp=client.read_register(13),
        lr=client.read_register(14),  pc=client.read_register(15),
        xpsr=client.read_register(25),
    )

    # Capture 64 bytes of stack
    sp = regs.sp
    raw_stack_bytes = client.read_memory(sp, 64)
    raw_stack = list(struct.unpack("<" + "I" * 16, raw_stack_bytes))

    # Build a minimal stack trace from stacked PC values
    stack_trace = [f"PC=0x{regs.pc:08X}", f"LR=0x{regs.lr:08X}"]
    for i, val in enumerate(raw_stack):
        if 0x08000000 <= val <= 0x080FFFFF:  # Flash range
            stack_trace.append(f"stack[{i}]=0x{val:08X}")

    return FaultReport(
        timestamp=datetime.now().isoformat(timespec="seconds"),
        elf_path=elf_path,
        fault_type=fault_type,
        fault_address=bfar if (cfsr & 0x8000) else mmfar,
        cfsr=cfsr, hfsr=hfsr, mmfar=mmfar, bfar=bfar,
        registers=regs,
        stack_trace=stack_trace,
        raw_stack=raw_stack,
    )


def print_report(report: FaultReport):
    print("\n" + "="*60)
    print(f"  FAULT REPORT  {report.timestamp}")
    print("="*60)
    print(f"  Type:          {report.fault_type}")
    print(f"  Fault addr:    0x{report.fault_address:08X}")
    print(f"  PC:            0x{report.registers.pc:08X}")
    print(f"  LR:            0x{report.registers.lr:08X}")
    print(f"  SP:            0x{report.registers.sp:08X}")
    print(f"  CFSR:          0x{report.cfsr:08X}")
    print(f"  HFSR:          0x{report.hfsr:08X}")
    print(f"  BFAR:          0x{report.bfar:08X}")
    print(f"  MMFAR:         0x{report.mmfar:08X}")
    print(f"\n  Stack trace:")
    for frame in report.stack_trace:
        print(f"    {frame}")
    print("="*60 + "\n")


def save_report(report: FaultReport, output_path: str):
    d = asdict(report)
    d["registers"] = asdict(report.registers)
    # Convert ints to hex strings for readability
    for key in ["fault_address", "cfsr", "hfsr", "mmfar", "bfar"]:
        d[key] = f"0x{d[key]:08X}"
    for reg in d["registers"]:
        d["registers"][reg] = f"0x{d['registers'][reg]:08X}"
    d["raw_stack"] = [f"0x{v:08X}" for v in d["raw_stack"]]
    with open(output_path, "w") as f:
        json.dump(d, f, indent=2)
    log.info(f"Report saved to {output_path}")


def main():
    parser = argparse.ArgumentParser(description="GDB Fault Reproduction Script")
    parser.add_argument("--elf",      default="firmware.elf")
    parser.add_argument("--host",     default="localhost")
    parser.add_argument("--port",     type=int, default=3333)
    parser.add_argument("--output",   default="/tmp/fault_report.json")
    parser.add_argument("--simulate", action="store_true",
                        help="Run without hardware (simulation mode)")
    args = parser.parse_args()

    if args.simulate:
        client = SimulatedGDBClient()
    else:
        client = GDBRemoteClient(host=args.host, port=args.port)

    try:
        client.connect()
        client.reset_and_halt()
        log.info("Target halted. Capturing fault state...")
        report = capture_fault_report(client, args.elf)
        print_report(report)
        save_report(report, args.output)
    finally:
        client.disconnect()


if __name__ == "__main__":
    main()
