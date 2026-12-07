/* BL33 calls the experimental non-returning EL3 recovery service. */
.section .text
.global _start
_start:
    mov x9, #0x210000
    mov sp, x9
    mov x9, #0x3de40000
    mov w10, #0x3539
    str w10, [x9]
    movz x0, #1
    movk x0, #0xf000, lsl #16
    smc #0
    mov x9, #0x3de40000
    mov w10, #0xdead
    str w10, [x9]
1:  wfe
    b 1b
