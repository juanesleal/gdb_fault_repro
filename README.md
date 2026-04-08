# GDB Fault Reproduction and Trace Capture

Automates ARM Cortex-M firmware fault reproduction and trace capture via the
GDB Remote Serial Protocol (RSP). Works with OpenOCD or J-Link GDB server.

## What It Does

1. Connects to a GDB server over TCP
2. Resets and halts the target
3. Reads all ARM fault status registers (CFSR, HFSR, BFAR, MMFAR)
4. Captures full register state (r0-r12, SP, LR, PC, xPSR)
5. Captures raw stack contents and reconstructs a stack trace
6. Identifies fault type from CFSR bit fields
7. Writes a structured JSON report

## Run in Simulation Mode (no hardware needed)

```bash
python gdb_fault_repro.py --simulate
```

## Run Against Real Hardware (OpenOCD)

```bash
# Start OpenOCD first:
openocd -f interface/stlink.cfg -f target/stm32f4x.cfg

# Then run the script:
python gdb_fault_repro.py --elf build/firmware.elf --host localhost --port 3333
```

## Output

```json
{
  "timestamp": "2025-10-14T09:32:01",
  "fault_type": "STKERR (bus fault on exception entry)",
  "fault_address": "0x20001A34",
  "cfsr": "0x00008200",
  "registers": {
    "pc": "0x0800132C",
    "lr": "0x080012AB",
    "sp": "0x20001A30"
  },
  "stack_trace": ["PC=0x0800132C", "LR=0x080012AB", "stack[2]=0x08001018"]
}
```

## Fault Types Decoded

The script decodes CFSR bit fields to identify the exact fault:

| Fault              | CFSR bit | Meaning                              |
|--------------------|----------|--------------------------------------|
| IACCVIOL           | 0x0001   | Instruction access violation         |
| DACCVIOL           | 0x0002   | Data access violation                |
| STKERR             | 0x1000   | Bus fault during exception stacking  |
| UNSTKERR           | 0x0800   | Bus fault during exception return    |
| PRECISERR          | 0x0200   | Precise data bus error               |

## Relevance

Developed to reflect the JTAG/GDB automation work done at Infiniti Electro-Optics
to reproduce firmware faults deterministically and capture actionable trace data
without manual GDB sessions.
