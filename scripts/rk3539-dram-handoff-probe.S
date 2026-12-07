/* Exercise a scratch DRAM window after BL31 without touching storage. */
.section .text
.global _start
_start:
    mov x19, #0x30000000
    mov x20, #0x38000000
    mov x21, #0x100000
    mov x22, #0
1:  str x22, [x19], #8
    subs x21, x21, #8
    b.ne 1b
    mov x0, #0xf0000000
    mov x1, #'.'
    smc #0
    mov x21, #0x100000
    cmp x19, x20
    b.lo 1b
    adr x19, message
2:  ldrb w1, [x19], #1
    cbz w1, 3f
    mov x0, #0xf0000000
    smc #0
    b 2b
3:  movz x0, #9
    movk x0, #0x8400, lsl #16
    smc #0
4:  wfe
    b 4b
message:
    .asciz "DRAM-WRITE-OK\n"
