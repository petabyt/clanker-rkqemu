/* RAM-only BL33: touch Linux-observed pages, then keep USB quiet for six seconds.
 * Scratch pages are not firmware reservations; this runs instead of Linux.
 * 0x3de40000 is a QEMU-observable completion word, not a firmware service.
 */
.section .text
.global _start
_start:
    mov x9, #0x210000
    mov sp, x9
    adr x20, start_message
    bl print
    adr x19, pages
1:  ldr x20, [x19], #8
    cbz x20, 3f
    mov x21, #4096
2:  str xzr, [x20], #8
    subs x21, x21, #8
    b.ne 2b
    b 1b
3:  adr x20, written_message
    bl print
    mrs x21, cntfrq_el0
    mrs x22, cntpct_el0
    mov x23, #6
    madd x22, x21, x23, x22
4:  mrs x23, cntpct_el0
    cmp x23, x22
    b.lo 4b
    adr x20, quiet_message
    bl print
    movz x19, #0x0000
    movk x19, #0x3de4, lsl #16
    mov w20, #0x3539
    str w20, [x19]
    mov x24, #12
5:  adr x20, alive_message
    bl print
    mrs x22, cntpct_el0
    add x22, x22, x21
6:  mrs x23, cntpct_el0
    cmp x23, x22
    b.lo 6b
    subs x24, x24, #1
    b.ne 5b
    adr x20, done_message
    bl print
/* Keep servicing EP0 and pending output after completion. */
7:  mov x0, #0xf0000000
    mov x1, #10
    smc #0
    mrs x22, cntpct_el0
    add x22, x22, x21
10: mrs x23, cntpct_el0
    cmp x23, x22
    b.lo 10b
    b 7b
print:
    stp x19, x30, [sp, #-16]!
    mov x19, x20
8:  ldrb w1, [x19], #1
    cbz w1, 9f
    mov x0, #0xf0000000
    smc #0
    b 8b
9:  ldp x19, x30, [sp], #16
    ret
.balign 8
pages:
    .quad 0x701000, 0x03a03000, 0x03a04000, 0x3de4c000
    .quad 0x3de57000, 0x3ed6b000, 0x3ed6c000
    .quad 0x3de4d000, 0x3de4e000, 0x3de4f000, 0x3de50000
    .quad 0x3de51000, 0x3de52000, 0x3de53000, 0x3de54000
    .quad 0x3de55000, 0x3de56000, 0
start_message: .asciz "PAGE-PROBE-START\n"
written_message: .asciz "PAGE-PROBE-WRITES-OK; QUIET 6S\n"
quiet_message: .asciz "PAGE-PROBE-QUIET-OK\n"
alive_message: .asciz "PAGE-PROBE-ALIVE\n"
done_message: .asciz "PAGE-PROBE-DONE\n"
