/* QEMU-only replacement for the pinned vendor resource reader at 0x20691c.
 * x0=destination, x1=name, x2=offset, x3=capacity; returns bytes or -ENOENT.
 * The test harness preloads a 640x360 24-bit BMP at 0x10000000. */
.text
.global _start
_start:
    mov x12, x30
    mov x4, x0
    mov x5, x1
    adr x6, logo_name
    bl compare_name
    cbz w0, matched
    mov x1, x5
    adr x6, kernel_name
    bl compare_name
    cbnz w0, missing
matched:
    movz x7, #0x8c36
    movk x7, #0xa, lsl #16 /* 691254 bytes */
    cmp x2, x7
    b.hs empty
    sub x7, x7, x2
    cmp x7, x3
    csel x7, x7, x3, ls
    mov x8, x7
    mov x6, #0x10000000
    add x6, x6, x2
    cbz x7, empty
1:  ldrb w9, [x6], #1
    strb w9, [x4], #1
    subs x7, x7, #1
    b.ne 1b
    mov x0, x8
    ret x12
empty:
    mov x0, #0
    ret x12
missing:
    mov x0, #-2
    ret x12
compare_name:
2:  ldrb w0, [x1], #1
    ldrb w10, [x6], #1
    cmp w0, w10
    b.ne 3f
    cbnz w0, 2b
    mov w0, #0
    ret
3:  mov w0, #1
    ret
logo_name: .asciz "logo.bmp"
kernel_name: .asciz "logo_kernel.bmp"
.balign 4
