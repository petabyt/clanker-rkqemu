/* Diagnostic EL3 service, linked at 0x700000 in an added ELF segment. */
.section .text
.global _start
_start:
    stp x9, x10, [sp, #-16]!
    mrs x9, nzcv
    .if KEEP_GADGET
    movz x10, #1
    movk x10, #0xf000, lsl #16
    cmp x0, x10
    b.ne 1f
    tbz x7, #0, forward
    b recovery
1:
    .endif

    .if SERROR_DIAG
    b 12f
/* Called instead of the pending-SError handler, then tail-calls it unchanged. */
.global serror_diagnostic
serror_diagnostic:
    stp x0, x1, [sp, #-16]!
    stp x2, x3, [sp, #-16]!
    stp x4, x5, [sp, #-16]!
    stp x29, x30, [sp, #-16]!
    sub sp, sp, #48
    ldr x4, [sp, #96] /* saved incoming x0 */
    str x4, [sp, #0]
    mrs x4, esr_el3
    str x4, [sp, #8]
    mrs x4, elr_el3
    str x4, [sp, #16]
    mrs x4, spsr_el3
    str x4, [sp, #24]
    mrs x4, isr_el1
    str x4, [sp, #32]
    mrs x4, far_el3
    str x4, [sp, #40]
    adr x5, serror_label
5:  ldrb w0, [x5], #1
    cbz w0, 6f
    bl diag_putchar
    b 5b
6:  mov x5, #0
7:  ldr x4, [sp, x5]
    mov x1, #60
8:  lsr x0, x4, x1
    and x0, x0, #15
    cmp x0, #10
    add x0, x0, #48
    b.lo 9f
    add x0, x0, #39
9:  bl diag_putchar
    subs x1, x1, #4
    b.ge 8b
    mov x0, #32
    bl diag_putchar
    add x5, x5, #8
    cmp x5, #48
    b.ne 7b
    mov x0, #10
    bl diag_putchar
    .if SERROR_RECOVERY
    /* Only a non-secure AArch64 SMC for our recovery service bypasses BL31. */
    ldr x4, [sp, #0]
    movz x5, #1
    movk x5, #0xf000, lsl #16
    cmp x4, x5
    b.ne 15f
    ldr x4, [sp, #8]
    ubfx x4, x4, #26, #6
    cmp x4, #0x17
    b.ne 15f
    mrs x4, scr_el3
    tbz x4, #0, 15f
    add sp, sp, #48
    ldp x29, x30, [sp], #16
    ldp x4, x5, [sp], #16
    ldp x2, x3, [sp], #16
    ldp x0, x1, [sp], #16
    b recovery
15:
    .endif
    add sp, sp, #48
    ldp x29, x30, [sp], #16
    ldp x4, x5, [sp], #16
    ldp x2, x3, [sp], #16
    ldp x0, x1, [sp], #16
    b bl31_serror
diag_putchar:
    movz x2, #0
    movk x2, #0xfdc5, lsl #16
    mov x3, #0x10000
10: ldr w2, [x2, #0x14]
    tbnz w2, #5, 11f
    movz x2, #0
    movk x2, #0xfdc5, lsl #16
    subs x3, x3, #1
    b.ne 10b
    ret
11: movz x2, #0
    movk x2, #0xfdc5, lsl #16
    str w0, [x2]
    ret
serror_label: .asciz "\nEL3-SERROR x0 esr elr spsr isr far: "
    .balign 4
12:
    .endif
    mov x10, #0xf0000000
    cmp x0, x10
    b.ne forward
    tbz x7, #0, forward
    .if KEEP_GADGET
    stp x6, x30, [sp, #-32]!
    str x1, [sp, #16]
    movz x16, #:abs_g0_nc:rk_usb_service
    movk x16, #:abs_g1:rk_usb_service
    blr x16
    ldr x0, [sp, #16]
    movz x16, #:abs_g0_nc:rk_log_put
    movk x16, #:abs_g1:rk_log_put
    blr x16
    movz x16, #:abs_g0_nc:rk_usb_service
    movk x16, #:abs_g1:rk_usb_service
    blr x16
    ldp x6, x30, [sp], #32
    mov x10, #0
    .else
    mov x10, #0x3539
    .endif
    str x10, [x6]
    ldp x9, x10, [sp], #16
    b bl31_exit
forward:
    msr nzcv, x9
    ldp x9, x10, [sp], #16
    tbz w0, #31, standard
    b bl31_fast
standard:
    b bl31_standard

    .if KEEP_GADGET
/* One-way diagnostic entry: keep polling the resident EP0 and log queues. */
recovery:
    .if RECOVERY_UART_CHECK
    adr x5, recovery_uart_message
13: ldrb w0, [x5], #1
    cbz w0, 14f
    bl diag_putchar
    b 13b
14:
    .endif
    .if !QUIET_RECOVERY
    adr x19, recovery_message
2:  ldrb w0, [x19], #1
    cbz w0, 3f
    movz x16, #:abs_g0_nc:rk_log_put
    movk x16, #:abs_g1:rk_log_put
    blr x16
    b 2b
3:
    .endif
4:  movz x16, #:abs_g0_nc:rk_usb_service
    movk x16, #:abs_g1:rk_usb_service
    blr x16
    b 4b
    .if !QUIET_RECOVERY
recovery_message: .asciz "RK3539-EL3-RECOVERY\n"
    .endif
    .if RECOVERY_UART_CHECK
recovery_uart_message: .asciz "\nEL3-UART-CHECK\n"
    .endif
    .endif
