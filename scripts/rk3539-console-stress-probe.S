/* Send more than one ring's worth of data, then reset through PSCI. */
.section .text
.global _start
_start:
    mov x19, #1200
1:  adr x20, message
2:  ldrb w1, [x20], #1
    cbz w1, 3f
    mov x0, #0xf0000000
    smc #0
    b 2b
3:  subs x19, x19, #1
    b.ne 1b
    adr x20, done
4:  ldrb w1, [x20], #1
    cbz w1, 5f
    mov x0, #0xf0000000
    smc #0
    b 4b
5:  movz x0, #9
    movk x0, #0x8400, lsl #16
    smc #0
6:  wfe
    b 6b
message:
    .asciz "0123456789abcdef\n"
done:
    .asciz "USB-STRESS-OK\n"
