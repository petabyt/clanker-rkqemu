/* Pinned U-Boot diagnostic: append characters/strings to a pre-zeroed buffer. */
.text
.global putc_hook
putc_hook:
    stp x1, x2, [sp, #-16]!
    mov x1, #0x12000000
    ldr w2, [x1]
    cmp w2, #0x1000
    b.hs 1f
    add x1, x1, x2
    strb w0, [x1, #4]
    sub x1, x1, x2
    add w2, w2, #1
    str w2, [x1]
1:  ldp x1, x2, [sp], #16
    cmp w0, #10
    b putc_return

.balign 16
.global puts_hook
puts_hook:
    stp x2, x3, [sp, #-16]!
    stp x4, x5, [sp, #-16]!
    mov x2, #0x12000000
    ldr w3, [x2]
    mov x4, x0
2:  ldrb w5, [x4], #1
    cbz w5, 3f
    cmp w3, #0x1000
    b.hs 3f
    add x2, x2, x3
    strb w5, [x2, #4]
    sub x2, x2, x3
    add w3, w3, #1
    b 2b
3:  str w3, [x2]
    ldp x4, x5, [sp], #16
    ldp x2, x3, [sp], #16
    mov x1, x18
    b puts_return
