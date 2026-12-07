/* Minimal ARM EABI init for a RAM-only stock-kernel display test. */
.syntax unified
.arch armv7-a
.arm
.global _start
.text
_start:
    ldr r0, =devdir
    movw r1, #0755
    mov r7, #39 /* mkdir */
    svc #0
    ldr r0, =path
    movw r1, #0x21b6 /* S_IFCHR | 0666 */
    movw r2, #0x10b /* major 1, minor 11 */
    mov r7, #14 /* mknod */
    svc #0
    ldr r0, =path
    mov r1, #1
    mov r2, #0
    mov r7, #5
    svc #0
    mov r4, r0
    ldr r0, =sysdir
    movw r1, #0755
    mov r7, #39 /* mkdir */
    svc #0
    ldr r0, =sysdir
    ldr r1, =sysdir
    ldr r2, =systype
    mov r3, #0
    mov r4, #0
    mov r7, #21 /* mount sysfs */
    svc #0
    ldr r0, =path
    mov r1, #1
    mov r7, #5
    svc #0
    mov r4, r0
    ldr r0, =status_path
    mov r1, #1
    mov r7, #5
    svc #0
    cmp r0, #0
    blt 5f
    mov r5, r0
    ldr r1, =detect
    mov r2, #6
    mov r7, #4
    svc #0
    cmp r0, #0
    blt 6f
    ldr r0, =detect_ok
    mov r1, #16
    bl log_label
    b 7f
6:  ldr r0, =detect_failed
    mov r1, #20
    bl log_label
7:
    mov r0, r5
    mov r7, #6
    svc #0
    b 4f
5:  cmn r0, #13
    beq 8f
    cmn r0, #30
    beq 9f
    ldr r0, =detect_open_failed
    mov r1, #29
    bl log_label
    b 4f
8:  ldr r0, =detect_eacces
    mov r1, #20
    bl log_label
    b 4f
9:  ldr r0, =detect_erofs
    mov r1, #19
    bl log_label
4:
    ldr r0, =status_label
    mov r1, #20
    bl log_label
    ldr r0, =status_path
    bl log_file
    ldr r0, =modes_label
    mov r1, #19
    bl log_label
    ldr r0, =modes_path
    bl log_file
    ldr r0, =message
    mov r1, #18
    bl log_label
    ldr r0, =kms_path
    ldr r1, =kms_argv
    mov r2, #0
    mov r7, #11 /* execve */
    svc #0
1:
    ldr r0, =delay
    mov r1, #0
    mov r7, #162
    svc #0
    b 1b
log_label:
    mov r2, r1
    mov r1, r0
    mov r0, r4
    mov r7, #4
    svc #0
    bx lr
log_file:
    push {r5, lr}
    mov r1, #0
    mov r7, #5
    svc #0
    cmp r0, #0
    blt 2f
    mov r5, r0
    ldr r1, =buffer
    mov r2, #255
    mov r7, #3
    svc #0
    cmp r0, #0
    ble 3f
    mov r2, r0
    mov r0, r4
    ldr r1, =buffer
    mov r7, #4
    svc #0
3:  mov r0, r5
    mov r7, #6
    svc #0
    pop {r5, pc}
2:  ldr r0, =missing
    mov r1, #8
    bl log_label
    pop {r5, pc}
.data
devdir: .asciz "/dev"
path: .asciz "/dev/kmsg"
message: .ascii "RK3539-ARM32-INIT\n"
message_end:
sysdir: .asciz "/sys"
systype: .asciz "sysfs"
status_path: .asciz "/sys/class/drm/card0-HDMI-A-1/status"
modes_path: .asciz "/sys/class/drm/card0-HDMI-A-1/modes"
status_label: .ascii "RK3539 HDMI status: "
modes_label: .ascii "RK3539 HDMI modes: "
missing: .ascii "missing\n"
detect: .ascii "detect"
detect_ok: .ascii "detect accepted\n"
detect_failed: .ascii "detect write failed\n"
detect_open_failed: .ascii "detect open for write failed\n"
detect_eacces: .ascii "detect open: EACCES\n"
detect_erofs: .ascii "detect open: EROFS\n"
kms_path: .asciz "/kms"
.balign 4
kms_argv: .word kms_path, 0
delay: .word 1, 0
.bss
.balign 4
buffer: .space 256
