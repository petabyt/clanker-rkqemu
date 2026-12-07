/* Sample DW watchdog after BL31 and remain active for ten seconds. */
.section .text
.global _start
_start:
    movz x22, #0xfe0b, lsl #16
    ldr w20, [x22]
    adr x19, label
1:  ldrb w1, [x19], #1
    cbz w1, 2f
    mov x0, #0xf0000000
    smc #0
    b 1b
2:  mov x21, #28
3:  lsr w1, w20, w21
    and w1, w1, #15
    add w1, w1, #'0'
    cmp w1, #'9'
    b.ls 4f
    add w1, w1, #39
4:  mov x0, #0xf0000000
    smc #0
    subs x21, x21, #4
    b.pl 3b
    mov x0, #0xf0000000
    mov x1, #10
    smc #0
    mrs x22, cntpct_el0
    mrs x23, cntfrq_el0
    mov x24, #10
    madd x22, x23, x24, x22
5:  mov x0, #0xf0000000
    mov x1, #'.'
    smc #0
    mov x20, #0x400000
6:  subs x20, x20, #1
    b.ne 6b
    mrs x20, cntpct_el0
    cmp x20, x22
    b.lo 5b
    movz x0, #9
    movk x0, #0x8400, lsl #16
    smc #0
7:  wfe
    b 7b
label:
    .asciz "BL33-WDT-CR="
