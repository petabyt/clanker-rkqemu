/* RAM-only EL2 probe: exercise the retained FuBoot console after BL31/OP-TEE. */
.section .text
.global _start
_start:
    mov x21, #10
1:  adr x19, message
2:  ldrb w1, [x19], #1
    cbz w1, 3f
    mov x0, #0xf0000000
    smc #0
    b 2b
3:  mov x20, #0x100000
4:  subs x20, x20, #1
    b.ne 4b
    subs x21, x21, #1
    b.ne 1b
    movz x0, #9
    movk x0, #0x8400, lsl #16
    smc #0 /* return to ROM/loader after the probe */
5:  wfe
    b 5b
message:
    .asciz "BL33-USB-PROBE\n"
