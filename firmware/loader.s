; omninet D RAM loader (Motorola 68000, big-endian)
; Entered via IRQ vector 68 (serial RX). Uploaded to RAM 0x00008000.
; Protocol after ready byte 'L':
;   host sends: addr32 (BE), len32 (BE), sum16 (BE, sum of payload bytes mod 65536), payload
;   loader replies 'G' on OK and calls addr; on bad checksum replies 'E' and waits for a new header.
; If the loaded program returns with RTS, the loader restores vector 68 and returns to firmware.
; Watchdog: the device resets unless register 0xFFFFF0BA is written periodically;
; all polling loops write 1 to it to keep the device alive during long transfers.

.text
.globl loader
loader:
    movem.l %d0-%d7/%a0-%a6, -(%a7)
    .short 0x46fc, 0x2700          ; move.w #$2700,%sr (supervisor, IRQ mask 7)
    lea 0x7f00, %a6
    move.l %a7, (%a6)             ; save interrupted-context SP
    lea 0x9000, %a7               ; loader stack

    move.l #0xfffff073, %a5       ; RX status
    move.l #0xfffff050, %a4       ; RX data
    move.l #0xfffff07c, %a3       ; TX status
    move.l #0xfffff032, %a2       ; TX data
    move.l #0xfffff0ba, %a1       ; watchdog kick

wait_trigger:
    move.w #1, (%a1)
    btst #0, (%a5)
    beq wait_trigger
    move.w (%a4), %d0             ; consume trigger byte, clear RX irq

    move.w #0x4c, %d0             ; 'L' ready
    bsr.w putc

read_header:
    moveq #0, %d1                 ; destination address
    moveq #4, %d2
rh_addr:
    bsr.w getc
    lsl.l #8, %d1
    or.l %d0, %d1
    sub.l #1, %d2
    bne rh_addr

    moveq #0, %d2                 ; length
    moveq #4, %d5
rh_len:
    bsr.w getc
    lsl.l #8, %d2
    or.l %d0, %d2
    sub.l #1, %d5
    bne rh_len

    moveq #0, %d3                 ; expected checksum
    moveq #2, %d5
rh_sum:
    bsr.w getc
    lsl.l #8, %d3
    or.l %d0, %d3
    sub.l #1, %d5
    bne rh_sum

    move.l %d1, %a0               ; destination pointer
    moveq #0, %d4                 ; running checksum
copy_loop:
    bsr.w getc
    move.b %d0, (%a0)+
    add.w %d0, %d4
    sub.l #1, %d2
    bne copy_loop

    cmp.w %d3, %d4
    beq sum_ok
    move.w #0x45, %d0             ; 'E' bad checksum
    bsr.w putc
    bra read_header

sum_ok:
    move.w #0x47, %d0             ; 'G' go
    bsr.w putc
    ; Restore the original RX vector before the program runs. This is needed
    ; for programs that reboot the device instead of returning via RTS.
    bsr.w restore_vector
    move.l %d1, %a0
    jsr (%a0)                     ; execute loaded program (RTS returns here)

exit_loader:
    bsr.w restore_vector
    lea 0x7f00, %a6
    move.l (%a6), %a7             ; restore interrupted-context SP
    movem.l (%a7)+, %d0-%d7/%a0-%a6
    rte

restore_vector:
    lea 0x110, %a6                ; vector 68
    move.l #0x0020817a, %a5       ; patched by host to the detected RX ISR
    move.l %a5, (%a6)
    rts

putc:
    move.w #1, (%a1)
    move.w (%a3), %d6
    beq putc
    and.w #0xff, %d0
    move.w %d0, (%a2)
    rts

getc:
    move.w #1, (%a1)
    btst #0, (%a5)
    beq getc
    move.w (%a4), %d0
    and.w #0xff, %d0
    rts
