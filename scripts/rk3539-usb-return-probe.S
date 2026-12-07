/* Does the first retained-console SMC return? Reset only after it does. */
.section .text
.global _start
_start:
    mov x0, #0xf0000000
    mov x1, #'R'
    smc #0
    movz x0, #9
    movk x0, #0x8400, lsl #16 /* PSCI_SYSTEM_RESET */
    smc #0
1:  wfe
    b 1b
