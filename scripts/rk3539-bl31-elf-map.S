/* QEMU diagnostic: add a 4 KiB RO executable EL3 mapping before xlat init. */
.section .text
.global _start
_start:
    stp x19, x30, [sp, #-16]!
    mov x19, x0
    mov x0, #0x700000
    mov x1, x0
    mov x2, #0x1000
    mov x3, #2
    bl mmap_add_region
    .if KEEP_GADGET
    mov x0, #0x710000
    mov x1, x0
    mov x2, #0x2000
    mov x3, #0x1a /* normal, read-write, non-secure DMA memory */
    bl mmap_add_region
    movz x0, #0x4000
    movk x0, #0xfafe, lsl #16
    mov x1, x0
    mov x2, #0x7000
    mov x3, #2
    bl mmap_add_region
    .endif
    mov x0, x19
    bl mmap_add_platform
    ldp x19, x30, [sp], #16
    ret
