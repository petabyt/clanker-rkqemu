/* Minimal AArch64 init: write one kernel-log marker without a shell. */
.section .text
.global _start
_start:
    mov x0, #-100
    adr x1, path
    mov x2, #1
    mov x3, #0
    mov x8, #56
    svc #0
    mov x19, x0
    adr x1, message
    mov x2, #21
    mov x8, #64
    svc #0
1:  adr x0, delay
    mov x1, #0
    mov x8, #101 /* nanosleep */
    svc #0
    mov x0, x19
    adr x1, heartbeat
    mov x2, #19
    mov x8, #64
    svc #0
    b 1b
path: .asciz "/dev/kmsg"
message: .ascii "RK3539-MICRO-INIT-OK\n"
heartbeat: .ascii "RK3539-MICRO-ALIVE\n"
.balign 8
delay: .quad 1, 0
