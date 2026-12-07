.section .text.boot, "ax"
.global _start
_start:
.ifdef DIRECT_EL3
    dsb sy
    mrs x9, sctlr_el3
    bic x9, x9, #1
    msr sctlr_el3, x9
    isb
.endif
    mov x9, #0x210000
    mov sp, x9
    b snapshot_main
