/* BL33 probe: record PSCI before/after and exact FuBoot SMC result. */
.section .text
.global _start
_start:
    mov x19, #0x3000000
    mov x0, #0x84000000
    smc #0
    str x0, [x19]
    mov x0, #0xf0000000
    mov x1, #'A'
    smc #0
    str x0, [x19, #8]
    mov x0, #0x84000000
    smc #0
    str x0, [x19, #16]
    mov x0, #0x1234
    str x0, [x19, #24]
1:  wfe
    b 1b
